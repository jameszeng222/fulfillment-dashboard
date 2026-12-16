"""Single managed site worker. Enable WMS with --wms after checking site grants."""
import argparse
import asyncio
import traceback
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from time import time, sleep

from app import core, hub_priority, hub_progress, hub_reconcile, winit
from app.hub_writer import exclusive, refresh_alerts
from app.ops_gateway import GatewayError
from app.sync_center import PERIODS, WMS_SECONDS
from deploy.carrier_incremental import sync_tracking, sync_winit, sync_yunexpress, TRACK_BATCH


def contention(exc):
    return (isinstance(exc, GatewayError) and exc.code in ("SYNC_BUSY", "FACTS_BUSY", "WMS_DB_BUSY")
            or isinstance(exc, sqlite3.OperationalError)
            and getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


def run_wms(lane):
    from app.wms_fulfillment_api import step, progress_for, failure_summary

    job = "wms_" + lane
    try:
        with exclusive("hub-wms-review" if lane == "review" else "hub-wms"):
            start = time()
            try:
                if lane == "completion":
                    from app import wms_completion
                    from app.wms_fulfillment_api import commit_window
                    checked, updated = asyncio.run(wms_completion.supplement(int(start), commit_window))
                    hub_progress.record(job, start, checked)
                    print(job, "checked", checked, "completed", updated, flush=True)
                    return max(30, WMS_SECONDS[lane] - (time()-start))
                if lane == "cancel_times":
                    from app import wms_cancel_clocks
                    count = asyncio.run(wms_cancel_clocks.supplement())
                    hub_progress.record(job, start, count)
                    return WMS_SECONDS[lane]
                if lane == "integrity":
                    from app import wms_integrity
                    from app.wms_fulfillment_api import commit_window
                    result = asyncio.run(wms_integrity.check(start, commit_window))
                    hub_progress.record(job, start, result["read"], due=result["mismatch"])
                    return WMS_SECONDS[lane]
                if lane == "late":
                    from app.hub_wms_late import reconcile
                    from app.wms_fulfillment_api import event_window, commit_window
                    result = asyncio.run(reconcile((int(start)-60)*1000, "hub-late", event_window, commit_window))
                    hub_progress.record(job, start, result["read"])
                    return 15 if result["more"] else WMS_SECONDS[lane]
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
            if lane == "review":
                return 60 if result.get("remaining") else max(5, WMS_SECONDS[lane] - (time()-start))
            return 2 if progress_for(job).get("due") else 60
    except GatewayError as error:
        if error.code == "SYNC_BUSY":
            return 15
        raise


class Scheduler:
    def __init__(self, limit, *, wms=False):
        self.jobs = {
            "daily_check": (hub_reconcile.run, PERIODS["daily_check"]),
            "track17": (lambda: sync_tracking(limit, fill=not self.draining), PERIODS["track17"]),
            "yunexpress": (sync_yunexpress, PERIODS["yunexpress"]),
            "track17_history": (lambda: sync_tracking(self.history_limit, historical=True), PERIODS["track17_history"]),
            "yunexpress_history": (partial(sync_yunexpress, historical=True), PERIODS["yunexpress_history"]),
            "alerts": (refresh_alerts, PERIODS["alerts"]),
            **{"winit_" + k: (partial(sync_winit, k), v) for k, v in winit.SYNC_INTERVALS.items()},
        }
        self.history_limit = 200
        self.wms = wms
        self.draining = False
        self.next_hour = 0

    def delay(self, job, result):
        interval = self.jobs[job][1]
        if job == "daily_check":
            return hub_priority.night_check(time(), time())-time()
        if job == "yunexpress":
            return 2 if result["checked"] else interval
        if job == "alerts":
            return 2 if result["processed"] >= 4000 else interval
        if job == "track17":
            # An hourly run can consist of several requests. Never fill the
            # catch-up batches with shipments that have just been refreshed.
            with core.ops() as db:
                db.execute("CREATE TABLE IF NOT EXISTS hub_hourly_tracking(id INTEGER PRIMARY KEY, next_at INTEGER)")
                db.execute("INSERT OR REPLACE INTO hub_hourly_tracking VALUES(1,?)", (int(self.next_hour),))
            self.draining = bool(result.get("remaining") and result["queried"])
            if self.draining:
                return 2
            return max(2, self.next_hour - time()) if self.next_hour else interval
        return interval

    def run(self, job):
        start = time()
        if job == "track17" and not self.draining:
            self.next_hour = start + PERIODS[job]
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
                print(job, "waiting", getattr(exc,"code","SQLITE_BUSY"), "next_seconds", 15, flush=True)
                return 15
            frames = traceback.extract_tb(exc.__traceback__)
            print(job, type(exc).__name__, [(frame.name,frame.lineno) for frame in frames[-4:]], flush=True)
            delay = 120 if job.startswith("winit_") or job in ("daily_check","track17") else self.jobs[job][1]
            state = "failed"
        hub_progress.record(job, start, count, state=state, due=result.get("remaining") if job == "track17" else result.get("overdue", result.get("differences")))
        print(job, state, "next_seconds", delay, flush=True)
        return delay

    def serve(self):
        last = {r["job"]: r for r in hub_progress.status()}
        due = {k: (last.get(k, {}).get("success") or 0) + interval
               for k, (_, interval) in self.jobs.items()}
        track = last.get("track17", {})
        # Run once after moving from short polls to hourly batches.
        if track.get("state") in ("ok", "partial"):
            due["track17"] = (track.get("attempted") or 0) + PERIODS["track17"]
            with core.ops() as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='hub_hourly_tracking'").fetchone():
                    due["track17"] = 0
                else:
                    row = db.execute("SELECT next_at FROM hub_hourly_tracking WHERE id=1").fetchone()
                    if row:
                        due["track17"] = row[0]
                        self.next_hour = row[0]
                        self.draining = bool(track.get("due"))
                if track.get("due"):
                    due["track17"] = 0
        for key in ("track17", "yunexpress"):
            if last.get(key, {}).get("state") in ("failed", "running"):
                due[key] = 0
        running = {}
        heartbeat = 0
        if self.wms:
            due.update({f"wms_{k}": 0 for k in WMS_SECONDS})
        started = time()
        due = {key: max(started, when) for key, when in due.items()}
        due["daily_check"] = hub_priority.night_check(started,last.get("daily_check",{}).get("success"))
        with ThreadPoolExecutor(max_workers=hub_priority.WORKERS) as pool:
            while True:
                if self.wms and time() >= heartbeat:
                    try:
                        hub_progress.record("wms_worker", time(), 0)
                        heartbeat = time() + 60
                    except sqlite3.OperationalError as exc:
                        if not contention(exc):
                            raise
                        heartbeat = time() + 5
                for job in list(running):
                    if running[job].done():
                        try:
                            delay = running.pop(job).result()
                        except Exception as error:
                            print(job, "worker_error", type(error).__name__, flush=True)
                            delay = 120
                        due[job] = time() + delay
                for job in hub_priority.ready(due, running, time()):
                    if job == "track17_history":
                        self.history_limit = 300 if len(running)<2 and not self.draining else 200
                    action, arg = (run_wms,job[4:]) if job.startswith("wms_") else (self.run,job)
                    running[job] = pool.submit(hub_priority.dispatch, job, action, arg)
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
