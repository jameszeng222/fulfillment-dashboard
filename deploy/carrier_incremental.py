"""Run bounded, independent carrier batches against the managed hub databases."""
import argparse
from time import sleep, monotonic, time
from functools import lru_cache
from hashlib import sha256

import track17
from backfill_tracking import ReadOnlyClient
from app import hub_tracking, hub_progress, postnet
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


class HubReader(ReadOnlyClient):
    def read(self, operation, payload):
        if operation not in ("gettracklist","gettrackinfo"):
            raise ValueError("Hub only reads registered shipments")
        return super().read(operation,payload)

    def tune(self, busy, backlog):
        # Shared by the regular and historical lanes, including retry pauses.
        with self.lock:
            self.base_interval = 1 / (1.0 if busy else 2.0 if backlog and self.requests>=20 else 1.5)
            if not self.throttles:
                self.interval = self.base_interval
            else:
                self.interval = max(self.interval,self.base_interval)


@lru_cache(maxsize=1)
def reader(token):
    return HubReader(token, requests_per_second=1.5)


def pressure():
    try:
        if time()-core.OPS_DB.with_name("hub-reader-wait").stat().st_mtime < 30:
            return True
    except OSError:
        pass
    return any(r["job"] in ("wms_created","wms_shipped","wms_signed") and
               (r["due"] or r["state"] in ("failed","waiting")) for r in hub_progress.status())


def save_changes(db, accepted, checks):
    # Hash all tracking content, including corrected older events, clocks,
    # milestones and risk data. No raw upstream payload is retained.
    db.execute("""CREATE TABLE IF NOT EXISTS hub_track_digest(
        number VARCHAR PRIMARY KEY, digest VARCHAR, saved TIMESTAMP)""")
    existing = {n:(outcome,digest) for n,outcome,digest in db.execute("""
        SELECT v.number, v.outcome,
          CASE WHEN s.查询时间=d.saved THEN d.digest END
        FROM trk_verification v LEFT JOIN hub_track_digest d USING(number)
        LEFT JOIN trk_status s ON s.单号=v.number
        WHERE v.number IN (SELECT unnest(?::VARCHAR[]))""",[[r[0] for r in checks]]).fetchall()} if core.columns(db,'trk_verification') else {}
    changed = {r[0] for r in checks if existing.get(r[0],(None,None))[0]!=r[4]}
    writes, hashes = [], []
    for item in accepted:
        number = track17.norm(item["number"])
        digest = sha256(json.dumps([item.get("carrier"),item.get("track_info")],
                                   sort_keys=True,separators=(",",":")).encode()).hexdigest()
        if existing.get(number,(None,None))[1]!=digest:
            changed.add(number)
            writes.append(item)
            hashes.append((number,digest))
    if writes:
        track17.save_many(db,writes)
        db.execute("""INSERT OR REPLACE INTO hub_track_digest
            SELECT d.number,d.digest,t.查询时间 FROM
              (SELECT unnest(?) AS number,unnest(?) AS digest) d
              JOIN trk_status t ON t.单号=d.number""",list(zip(*hashes)))
    return changed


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
            changed = apply_track_batch(db, by_number, batch, totals, checked_at=checked,
                                        event_delays=event_delays,save_results=save_changes)
            totals["unchanged"] += len(numbers)-len(changed)
            # Time-based alerts still need reconsideration without new events.
            if len(changed)<len(numbers):
                db.execute("CREATE TABLE IF NOT EXISTS hub_alert_queue(履约单号 VARCHAR PRIMARY KEY)")
                db.execute("""INSERT OR IGNORE INTO hub_alert_queue
                    SELECT 履约单号 FROM fct_order WHERE 单号归一 IN (SELECT unnest(?::VARCHAR[]))""",
                    [list(set(numbers)-changed)])
            if not changed:
                db.commit()
                return
            db.execute("""
                CREATE TEMP TABLE carrier_scope AS SELECT * FROM fct_order
                WHERE 单号归一 IN (SELECT unnest(?::VARCHAR[]))
            """, [list(changed)])
            refresh_carrier_scope(db)
            db.commit()
        except BaseException:
            db.rollback()
            raise


def refresh_carrier_scope(db):
    postnet.refresh(db,"carrier_scope")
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


def reconcile_postnet(*, commit=False):
    """Rebuild the affected fulfillment projections and enqueue scoped alerts."""
    with facts_writer() as db:
        db.begin()
        old = f"OR o.履约单号 IN (SELECT 履约单号 FROM {postnet.TABLE})" if core.columns(db,postnet.TABLE) else ""
        db.execute(f"""CREATE TEMP TABLE carrier_scope AS SELECT o.* FROM fct_order o
            JOIN {track_lookup.TABLE} t USING(履约单号)
            WHERE ({postnet.channel('o')} AND t.状态 IN {postnet.ELIGIBLE} AND (t.状态='AvailableForPickup' OR {postnet.explicit('t')})) {old}""")
        refresh_carrier_scope(db)
        counts = db.execute(f"""SELECT count(*),count(*) FILTER(WHERE a.统计妥投北京时间=p.instant+INTERVAL '8 hours'),
            count(*) FILTER(WHERE t.状态='Delivered' AND t.子状态 IN {postnet.SUBS}),count(*) FILTER(WHERE a.物流分钟<0)
            FROM {postnet.TABLE} p LEFT JOIN fct_analytics a USING(履约单号)
            LEFT JOIN {track_lookup.TABLE} t USING(履约单号)""").fetchone()
        if counts[0]!=counts[1] or counts[0]!=counts[2] or counts[3]:
            raise ValueError("PostNet delivery read-back mismatch")
        db.commit() if commit else db.rollback()
        return counts[0]


def sync_tracking(limit=TRACK_BATCH, *, historical=False):
    if not 1 <= limit <= TRACK_BATCH:
        raise ValueError("Invalid tracking batch limit")
    token = os.environ.get("TRACK17_TOKEN", "").strip()
    if not token:
        raise RuntimeError("missing Track17 config")
    with exclusive("hub-track17"):
        run_id = tracking_sync.begin_poll(historical=historical)
        stats = {}
        try:
            busy = pressure()
            if busy:
                limit = min(limit,1600)
            with closing(core.duck()) as db:
                if historical:
                    candidates = tracking_freshness.candidates(db,limit,historical=True,stats=stats)
                else:
                    candidates = hub_tracking.select_batch(db,limit,stats)
                known = hub_tracking.known_carriers(db,candidates)
            client = reader(token)
            requests, throttles, successful = client.requests, client.throttles, client.successful
            backlog = not historical and stats["remaining"]>=limit
            client.tune(busy,backlog)
            by_number = {row[0]: row[1:] for row in candidates}
            totals = Counter()
            event_delays = []
            slow = busy
            for batch in track_batches(candidates, token, client=client,known=known):
                numbers, registered, found, failed, pending = batch
                busy = pressure()
                client.tune(busy,backlog)
                slow |= busy
                size = 80 if busy else 160
                for offset in range(0,len(numbers),size):
                    group = numbers[offset:offset+size]
                    start = monotonic()
                    write_tracks(by_number,(group,registered,found,failed,pending),totals,event_delays)
                    sleep(1.2 if busy or monotonic()-start>2 else .6)
            stats.update(requests=client.requests-requests, successful=client.successful-successful,
                         throttles=client.throttles-throttles,
                         rate=round(1/client.interval,2), cached=len(known),
                         unchanged=totals["unchanged"], slow=slow)
            overdue = stats["remaining"]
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
