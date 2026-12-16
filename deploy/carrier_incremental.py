"""Run bounded, independent carrier batches against the managed hub databases."""
import argparse
from time import sleep
from contextlib import closing
from datetime import datetime, timezone, timedelta
from collections import Counter
import json
import os

from app.hub_writer import exclusive, facts_writer, queue_alerts, refresh_scans
from rolling_update import track_batches, apply_track_batch
from app import core, track_lookup, tracking_freshness, tracking_sync, winit_sync, yunexpress
from app.carrier_delivery import DELIVERED_BJ, DELIVERED_UTC, DELIVERY_CLOCK, DELIVERY_SOURCE, reporting_facts

TRACK_BATCH = 4000
YUN_BATCH = 48
WINIT_ROW_LIMIT = 100000


def write_tracks(by_number, batch, totals, event_delays):
    numbers = batch[0]
    with facts_writer() as db:
        db.begin()
        try:
            # A newer push arriving during the network request must win.
            latest = db.execute("""
                SELECT 单号,carrier,最新事件时间,状态 FROM trk_status
                WHERE 单号 IN (SELECT unnest(?::VARCHAR[]))
            """, [numbers]).fetchall()
            for number, carrier, event, status in latest:
                row = by_number[number]
                by_number[number] = (*row[:2], carrier, event, status, row[-1])
            checked = datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
            apply_track_batch(db, by_number, batch, totals, checked_at=checked, event_delays=event_delays)
            db.execute("""
                CREATE TEMP TABLE carrier_scope AS SELECT * FROM fct_order
                WHERE 单号归一 IN (SELECT unnest(?::VARCHAR[]))
            """, [numbers])
            projection = track_lookup.projection(db, orders="carrier_scope")
            db.execute("CREATE TEMP TABLE next_lookup AS " + projection)
            db.execute(f"DELETE FROM {track_lookup.TABLE} USING next_lookup n "
                       f"WHERE {track_lookup.TABLE}.履约单号=n.履约单号")
            db.execute(f"INSERT INTO {track_lookup.TABLE} BY NAME SELECT * FROM next_lookup")
            measured = reporting_facts(db, "carrier_scope", page_only=True)
            columns = ("物流分钟", DELIVERED_BJ, DELIVERED_UTC, DELIVERY_CLOCK, DELIVERY_SOURCE)
            assignments = ",".join(f"{field}=n.{field}" for field in columns)
            db.execute(f"UPDATE fct_analytics a SET {assignments} FROM {measured} n "
                       "WHERE n.履约单号=a.履约单号")
            refresh_scans(db, "carrier_scope")
            queue_alerts(db, "carrier_scope")
            db.commit()
        except BaseException:
            db.rollback()
            raise


def sync_tracking(limit=TRACK_BATCH, *, historical=False, fill=False):
    if not 1 <= limit <= TRACK_BATCH:
        raise ValueError("Invalid tracking batch limit")
    token = os.environ.get("TRACK17_TOKEN", "").strip()
    if not token:
        raise RuntimeError("missing Track17 config")
    with exclusive("hub-track17"):
        run_id = tracking_sync.begin_poll(historical=historical)
        stats = {}
        try:
            with closing(core.duck()) as db:
                candidates = tracking_freshness.candidates(db, limit, historical=historical, fill=fill, stats=stats, tiered=True)
            by_number = {row[0]: row[1:] for row in candidates}
            totals = Counter()
            event_delays = []
            for batch in track_batches(candidates, token):
                numbers, registered, found, failed, pending = batch
                for offset in range(0, len(numbers), 80):
                    group = numbers[offset:offset+80]
                    write_tracks(by_number, (group, registered, found, failed, pending), totals, event_delays)
                    # Give waiting report readers a turn before reacquiring the DuckDB file.
                    sleep(.8)
            with closing(core.duck()) as db:
                if historical:
                    overdue = db.execute(tracking_freshness.scope(db, historical=True) + """
                        SELECT count(DISTINCT number) FROM scope
                        WHERE checked_at IS NULL OR checked_at<=now-INTERVAL '7 days'
                    """).fetchone()[0]
                else:
                    overdue = tracking_freshness.coverage(db)["overdueAttempts"]
            if event_delays:
                event_delays.sort()
                stats.update(advanced=len(event_delays), eventMinutesP50=event_delays[(len(event_delays)-1)//2],
                             eventMinutesP95=event_delays[(len(event_delays)*95-1)//100])
            result = {"queried": len(candidates), "overdue": overdue, **stats,
                      **{k: totals[k] for k in ("accepted", "with_events", "verified", "unmatched",
                                                "empty", "read_error", "carrier_conflict", "older")}}
            if candidates and totals["read_error"] == len(candidates):
                raise RuntimeError("Tracking requests failed")
        except Exception:
            with core.ops() as db:
                tracking_sync.finish_poll(db, run_id, "failed", {"reason": "carrier_sync_failed"}, historical=historical)
            raise
        with core.ops() as db:
            tracking_sync.finish_poll(db, run_id, "ok", result, historical=historical)
        return result


def sync_yunexpress(*, historical=False):
    if not all(os.environ.get("YUNEXPRESS_" + key) for key in ("APP_ID", "APP_SECRET", "SOURCE_KEY")):
        raise RuntimeError("missing YunExpress config")
    return {"checked": yunexpress.sync_batch(yunexpress.Client(yunexpress.load_config()),
                                             16 if historical else YUN_BATCH, recent_days=30, historical=historical)}


def sync_winit(dataset="fees"):
    from app.winit import SYNC_INTERVALS
    interval = SYNC_INTERVALS[dataset]
    winit_sync.record_periodic_start(dataset)
    try:
        days = {"fees": 2, "outbounds": 7, "age": 3}.get(dataset)
        if dataset == "age":
            with core.ops() as db:
                row = db.execute("SELECT snapshot_day FROM winit_sync_state WHERE dataset='age'").fetchone()
            if row and row[0]:
                today = datetime.now(timezone(timedelta(hours=8))).date()
                days = min(7, max(3, (today-datetime.fromisoformat(row[0]).date()).days-1))
        winit_sync.refresh(dataset, days,
                           fee_row_limit=WINIT_ROW_LIMIT)
    except Exception:
        winit_sync.record_periodic_finish(dataset, "retrying", 120)
        raise
    winit_sync.record_periodic_finish(dataset, "ok", interval)
    with core.ops() as db:
        if dataset == "stock":
            processed = db.execute("""SELECT count(*) FROM winit_stock
                WHERE day=(SELECT snapshot_day FROM winit_sync_state WHERE dataset='stock')""").fetchone()[0]
        else:
            processed = db.execute("""SELECT sum(rows) FROM winit_sync_day
                WHERE dataset=? AND attempted_at>=(SELECT started_at FROM winit_periodic_sync WHERE dataset=?)""",
                (dataset, dataset)).fetchone()[0]
    return {"dataset": dataset, "processed": processed or 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("carrier", choices=("track17", "yunexpress", "winit"))
    args = parser.parse_args()
    # The managed launcher and the site's existing service environment supply the credentials.
    if not core.DUCK_DB.is_file() or not core.OPS_DB.is_file() or not core.managed_hub_site():
        raise SystemExit("managed_site_database_missing")
    action = {"track17": sync_tracking, "yunexpress": sync_yunexpress, "winit": sync_winit}[args.carrier]
    try:
        result = action()
    except Exception as exc:
        print(json.dumps({"carrier": args.carrier, "ok": False, "error_type": type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
    print(json.dumps({"carrier": args.carrier, "ok": True, **result}), flush=True)


if __name__ == "__main__":
    main()
