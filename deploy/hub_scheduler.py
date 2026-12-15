"""Foreground site worker. No WMS calls. Run one instance under the managed launcher."""
import argparse
import traceback
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from time import time, sleep

from app import core, hub_progress, winit
from app.hub_writer import exclusive, refresh_alerts
from deploy.carrier_incremental import sync_tracking, sync_winit, sync_yunexpress, TRACK_BATCH


class Scheduler:
    def __init__(self, limit):
        self.jobs = {
            "track17": (partial(sync_tracking, limit), 300),
            "yunexpress": (sync_yunexpress, 180),
            "alerts": (refresh_alerts, 60),
            **{"winit_" + k: (partial(sync_winit, k), v) for k, v in winit.SYNC_INTERVALS.items()},
        }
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
            frames = traceback.extract_tb(exc.__traceback__)
            print(job, type(exc).__name__, [(frame.name,frame.lineno) for frame in frames[-4:]], flush=True)
            delay = 120 if job.startswith("winit_") else self.jobs[job][1]
            state = "failed"
        hub_progress.record(job, start, count, state=state, due=result.get("overdue"))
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
        with ThreadPoolExecutor(max_workers=5) as pool:
            while True:
                for job in list(running):
                    if running[job].done():
                        due[job] = time() + running.pop(job).result()
                for job in sorted(due, key=due.get):
                    if job in running or time() < due[job]:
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
    args = parser.parse_args()
    if not core.managed_hub_site() or not core.DUCK_DB.is_file() or not core.OPS_DB.is_file():
        raise SystemExit("managed_site_database_missing")
    winit.init_store()
    with exclusive("hub-scheduler"):
        scheduler = Scheduler(args.track_limit)
        if args.once:
            scheduler.run(args.once)
            if next(r for r in hub_progress.status() if r["job"] == args.once)["state"] != "ok":
                raise SystemExit(1)
        else:
            scheduler.serve()


if __name__ == "__main__":
    main()
