"""Run small, independent carrier batches against the managed hub databases."""
import argparse
from contextlib import closing
from datetime import datetime
import json
import os

import duckdb

import track17
from app import core, track_lookup, tracking_freshness, tracking_sync, winit_sync, yunexpress
from app.carrier_delivery import DELIVERED_BJ, DELIVERED_UTC, DELIVERY_CLOCK, DELIVERY_SOURCE, reporting_facts

TRACK_BATCH = 20
YUN_BATCH = 8
WINIT_ROW_LIMIT = 25000


def track_candidates():
    with closing(core.duck()) as db:
        checks = tracking_freshness.TABLE
        join = f"LEFT JOIN {checks} v ON v.number=t.单号" if core.columns(db, checks) else ""
        checked = "greatest(t.查询时间,v.checked_at)" if join else "t.查询时间"
        return dict(db.execute(f"""
            WITH cutoff AS (SELECT max(签出时间) - INTERVAL '21 days' AS start_at FROM fct_order)
            SELECT t.单号,t.carrier FROM trk_status t {join}
            WHERE t.carrier > 0 AND t.是否签收 IS DISTINCT FROM TRUE
              AND coalesce({checked},TIMESTAMP '2000-01-01') < localtimestamp - INTERVAL '110 minutes'
              AND EXISTS (SELECT 1 FROM fct_order o, cutoff
                          WHERE o.单号归一=t.单号 AND o.签出时间>=cutoff.start_at
                            AND o.状态 IS DISTINCT FROM '已取消')
            ORDER BY {checked} NULLS FIRST,t.单号 LIMIT ?
        """, [TRACK_BATCH]).fetchall())


def write_tracks(candidates, accepted):
    counts = {"updated": 0, "new_events": 0}
    if not candidates:
        return counts
    with closing(duckdb.connect(str(core.DUCK_DB))) as db:
        db.begin()
        try:
            now = datetime.now()
            checks = [(number, carrier, now, None, "read_error", None, None)
                      for number, carrier in candidates.items() if number not in accepted]
            event_count = sum(len(group.get("events") or []) for row in accepted.values()
                              for group in ((row.get("track_info") or {}).get("tracking") or {}).get("providers") or [])
            if event_count > 2500:
                raise ValueError("17TRACK response exceeded the batch event limit")
            for number, entry in accepted.items():
                info = entry.get("track_info") or {}
                latest = track17._stored_utc(info.get("latest_event") or {})
                status = (info.get("latest_status") or {}).get("status")
                old = db.execute(
                    "SELECT 最新事件时间,是否签收,carrier FROM trk_status WHERE 单号=?", [number]
                ).fetchone()
                if not old or old[1] or int(entry["carrier"]) != old[2] or not status:
                    continue
                if old[0] and (not latest or latest < old[0]):
                    checks.append((number, old[2], now, None, "older", None, None))
                    continue
                before = db.execute("SELECT count(*) FROM trk_event WHERE 单号=?", [number]).fetchone()[0]
                track17.save_one(db, entry)
                after = db.execute("SELECT count(*) FROM trk_event WHERE 单号=?", [number]).fetchone()[0]
                counts["new_events"] += after - before
                counts["updated"] += 1
                checks.append((number, old[2], now, now if latest else None,
                               "verified" if latest else "empty", None, None))
            if checks:
                tracking_freshness.save_checks(db, checks)
            db.execute("""
                CREATE TEMP TABLE carrier_scope AS SELECT * FROM fct_order
                WHERE 单号归一 IN (SELECT unnest(?::VARCHAR[]))
            """, [list(candidates)])
            projection = track_lookup.projection(db).replace("FROM fct_order o", "FROM carrier_scope o")
            db.execute("CREATE TEMP TABLE next_lookup AS " + projection)
            db.execute(f"DELETE FROM {track_lookup.TABLE} USING next_lookup n "
                       f"WHERE {track_lookup.TABLE}.履约单号=n.履约单号")
            db.execute(f"INSERT INTO {track_lookup.TABLE} BY NAME SELECT * FROM next_lookup")
            measured = reporting_facts(db, "carrier_scope", page_only=True)
            columns = ("物流分钟", DELIVERED_BJ, DELIVERED_UTC, DELIVERY_CLOCK, DELIVERY_SOURCE)
            assignments = ",".join(f"{field}=n.{field}" for field in columns)
            db.execute(f"UPDATE fct_analytics a SET {assignments} FROM {measured} n "
                       "WHERE n.履约单号=a.履约单号")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return counts


def sync_tracking():
    token = os.environ.get("TRACK17_TOKEN", "").strip()
    if not token:
        raise RuntimeError("missing Track17 config")
    run_id = tracking_sync.begin_poll()
    try:
        candidates = track_candidates()
        accepted, rejected = track17.get_trackinfo(token, candidates) if candidates else ({}, {})
        result = {"queried": len(candidates), "with_events": sum(
            any(group.get("events") for group in ((row.get("track_info") or {}).get("tracking") or {}).get("providers") or [])
            for row in accepted.values()), "rejected": len(rejected), **write_tracks(candidates, accepted)}
    except Exception:
        with core.ops() as db:
            tracking_sync.finish_poll(db, run_id, "failed", {"reason": "carrier_sync_failed"})
        raise
    with core.ops() as db:
        tracking_sync.finish_poll(db, run_id, "ok", result)
    return result


def sync_yunexpress():
    if not all(os.environ.get("YUNEXPRESS_" + key) for key in ("APP_ID", "APP_SECRET", "SOURCE_KEY")):
        raise RuntimeError("missing YunExpress config")
    return {"checked": yunexpress.sync_batch(yunexpress.Client(yunexpress.load_config()),
                                             YUN_BATCH, recent_days=14)}


def sync_winit():
    winit_sync.record_periodic_start("fees")
    try:
        winit_sync.refresh("fees", 2, fee_row_limit=WINIT_ROW_LIMIT)
    except Exception:
        winit_sync.record_periodic_finish("fees", "retrying", 7200)
        raise
    winit_sync.record_periodic_finish("fees", "ok", 7200)
    with core.ops() as db:
        day_rows = db.execute("SELECT day,rows FROM winit_sync_day WHERE dataset='fees' "
                              "ORDER BY day DESC LIMIT 2").fetchall()
    return {"days": [list(row) for row in day_rows]}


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
