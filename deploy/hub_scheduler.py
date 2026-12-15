"""Single managed site worker. Enable WMS with --wms after checking site grants."""
import argparse
import asyncio
import traceback
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from time import time, sleep

from app import core, hub_progress, hub_reconcile, winit
from app.hub_writer import exclusive, refresh_alerts
from app.ops_gateway import GatewayError
from app.sync_center import PERIODS, WMS_SECONDS
from deploy.carrier_incremental import sync_tracking, sync_winit, sync_yunexpress, TRACK_BATCH


def contention(exc):
    return isinstance(exc, GatewayError) and exc.code in ("SYNC_BUSY", "FACTS_BUSY", "WMS_DB_BUSY")


def run_wms(lane):
    from app.wms_fulfillment_api import step, progress_for, failure_summary

    job = "wms_" + lane
    try:
        with exclusive("hub-wms"):
            start = time()
            try:
                result = asyncio.run(step(lane, "hub-scheduler", start))
            except Exception as error:
                if contention(error):
                    hub_progress.record(job, start, None, state="waiting")
                    return 15
                failure_summary(job, error)
                hub_progress.record(job, start, 0, state="failed")
                return 120
            if result.get("waiting"):
                return 60
            return 2 if progress_for(job).get("due") else 60
    except GatewayError as error:
        if error.code == "SYNC_BUSY":
            return 15
        raise


class Scheduler:
    def __init__(self, limit, *, wms=False):
        self.jobs = {
            "daily_check": (hub_reconcile.run, PERIODS["daily_check"]),
            "track17": (partial(sync_tracking, limit), PERIODS["track17"]),
            "yunexpress": (sync_yunexpress, PERIODS["yunexpress"]),
            "track17_history": (partial(sync_tracking, 100, historical=True), PERIODS["track17_history"]),
            "yunexpress_history": (partial(sync_yunexpress, historical=True), PERIODS["yunexpress_history"]),
            "alerts": (refresh_alerts, PERIODS["alerts"]),
            **{"winit_" + k: (partial(sync_winit, k), v) for k, v in winit.SYNC_INTERVALS.items()},
        }
        self.wms = wms
        self.previous = None
        self.stalled = 0
        self.rounds = 0

    def delay(self, job, result):
        interval = self.jobs[job][1]
        if job == "yunexpress":
            return 2 if result["checked"] else interval
        if job == "alerts":
            return 2 if result["processed"] >= 4000 else interval
        if job == "track17":
            overdue = result["overdue"]
            self.stalled = self.stalled + 1 if self.previous is not None and overdue >= self.previous else 0
            self.previous = overdue
            self.rounds += 1
            if overdue and self.stalled >= 2:
                self.stalled = self.rounds = 0
                self.previous = None
                raise RuntimeError("Tracking backlog stalled")
            if overdue and result["queried"] and self.rounds < 10:
                return 2
            self.rounds = 0
            self.previous = None
        return interval

    def run(self, job):
        start = time()
        hub_progress.record(job, start, None, state="running")
        result = {}
        count = 0
        try:
            result = self.jobs[job][0]()
            count = result.get("queried", result.get("checked", result.get("processed")))
            delay = self.delay(job, result)
            state = "partial" if result.get("read_error") else "ok"
        except Exception as exc:
            if contention(exc):
                hub_progress.record(job, start, None, state="waiting")
                print(job, "waiting", exc.code, "next_seconds", 15, flush=True)
                return 15
            frames = traceback.extract_tb(exc.__traceback__)
            print(job, type(exc).__name__, [(frame.name,frame.lineno) for frame in frames[-4:]], flush=True)
            delay = 120 if job.startswith("winit_") or job == "daily_check" else self.jobs[job][1]
            state = "failed"
        hub_progress.record(job, start, count, state=state, due=result.get("overdue", result.get("differences")))
        print(job, state, "next_seconds", delay, flush=True)
        return delay

    def serve(self):
        last = {r["job"]: r for r in hub_progress.status()}
        due = {k: (last.get(k, {}).get("success") or 0) + interval
               for k, (_, interval) in self.jobs.items()}
        for key in ("track17", "yunexpress"):
            if last.get(key, {}).get("state") in ("failed", "running"):
                due[key] = 0
        running = {}
        heartbeat = 0
        if self.wms:
            due.update({f"wms_{k}": 0 for k in WMS_SECONDS})
        with ThreadPoolExecutor(max_workers=5) as pool:
            while True:
                if self.wms and time() >= heartbeat:
                    hub_progress.record("wms_worker", time(), 0)
                    heartbeat = time() + 60
                for job in list(running):
                    if running[job].done():
                        try:
                            delay = running.pop(job).result()
                        except Exception as error:
                            print(job, "worker_error", type(error).__name__, flush=True)
                            delay = 120
                        due[job] = time() + delay
                for job in sorted(due, key=due.get):
                    if job in running or time() < due[job]:
                        continue
                    if job.startswith("wms_"):
                        if not any(k.startswith("wms_") for k in running):
                            running[job] = pool.submit(run_wms, job[4:])
                        continue
                    if any(job in pair and any(k in running for k in pair) for pair in
                           (("track17","track17_history"),("yunexpress","yunexpress_history"))):
                        continue
                    # Slow outbound pages must not starve stock, age and fee refreshes.
                    # WinitClient.get still shares the same request pacing lock across workers.
                    if job in ("winit_stock", "winit_age", "winit_fees") and any(
                            k in running for k in ("winit_stock", "winit_age", "winit_fees")):
                        continue
                    running[job] = pool.submit(self.run, job)
                sleep(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--track-limit", type=int, choices=(160, 800, TRACK_BATCH), default=TRACK_BATCH)
    parser.add_argument("--once", choices=tuple(Scheduler(160).jobs))
    parser.add_argument("--wms", action="store_true", help="Run WMS lanes in the same foreground scheduler")
    args = parser.parse_args()
    if args.wms and args.once:
        parser.error("--wms requires continuous scheduling")
    if args.wms:
        from app.ops_gateway import https_url, setting
        if not https_url("OPS_SITE_MCP_URL") or not setting("OPS_SITE_MCP_KEY"):
            parser.error("WMS requires the managed site MCP configuration")
    if not core.managed_hub_site() or not core.DUCK_DB.is_file() or not core.OPS_DB.is_file():
        raise SystemExit("managed_site_database_missing")
    winit.init_store()
    with exclusive("hub-scheduler"):
        scheduler = Scheduler(args.track_limit, wms=args.wms)
        if args.once:
            scheduler.run(args.once)
            if next(r for r in hub_progress.status() if r["job"] == args.once)["state"] != "ok":
                raise SystemExit(1)
        else:
            scheduler.serve()


if __name__ == "__main__":
    main()
