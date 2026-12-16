"""Daily WMS creation counts, checked off the web request path. All windows are Beijing time."""
from contextlib import closing
from datetime import datetime, timedelta
from time import time

from . import core, wms_fulfillment as wms

DAYS = 30
SCHEMA = """CREATE TABLE IF NOT EXISTS hub_creation_check(
    day TEXT PRIMARY KEY, cutoff INTEGER, upstream INTEGER, upstream_canceled INTEGER,
    checked INTEGER, attempted INTEGER, failed INTEGER DEFAULT 0)"""


def _days(now):
    today = datetime.fromtimestamp(now, wms.BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
    return [(today - timedelta(days=i)) for i in range(DAYS)]


def _history(db):
    db.execute(SCHEMA)
    return {row["day"]: dict(row) for row in db.execute("SELECT * FROM hub_creation_check")}


def select_day(days, history, now, cursor):
    # Each pass makes at most two upstream count calls. Prioritize recent,
    # completed windows. A failing day must not block the other days.
    options = []
    for age, day in enumerate(days):
        first = int(day.timestamp()) * 1000
        stop = min(first + 86400000, cursor, int(now // 60 - 1) * 60000)
        if stop <= first or (age and stop < first + 86400000):
            continue
        row = history.get(day.date().isoformat(), {})
        if row.get("failed") and now - row["attempted"] < 900:
            continue
        ttl = 900 if age < 2 else 3600 if age < 4 else 86400
        checked = row.get("checked") or 0
        if age and row.get("cutoff") != stop:
            checked = 0
        if now - checked >= ttl:
            options.append((min(age, 3), checked, age, first, stop))
    if options:
        _, _, age, first, stop = min(options)
        return days[age].date().isoformat(), first, stop


def _counts(days, cutoff):
    with closing(core.duck()) as db:
        rows = db.execute("""SELECT CAST(创建时间 AS DATE), count(*),
                count(*) FILTER (WHERE 状态='已取消'),
                count(*) FILTER (WHERE 状态 IS DISTINCT FROM '已取消' AND 签出时间 IS NULL)
            FROM fct_order WHERE 创建时间>=? AND 创建时间<? GROUP BY 1""",
            [days[-1].replace(tzinfo=None), wms.local_time(cutoff)]).fetchall()
    return {d.isoformat(): (total, canceled, pending) for d, total, canceled, pending in rows}


def latest(now):
    # The dashboard polls SQLite only, even during a long WMS read.
    with core.ops() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='hub_creation_summary'").fetchone():
            return None
        rows = db.execute("SELECT * FROM hub_creation_summary ORDER BY day DESC").fetchall()
    oldest = _days(now)[-1].date().isoformat()
    return [dict(row) for row in rows if row['day'] >= oldest]


async def check(now, commit):
    days = _days(now)
    with core.ops() as db:
        history = _history(db)
        progress = db.execute("SELECT cursor_ms FROM hub_progress WHERE job='wms_created'").fetchone()
    cursor = (progress and progress[0]) or 0
    choice = select_day(days, history, now, cursor)
    error = None
    checked = None
    if choice:
        day, first, stop = choice
        try:
            total = await wms.fetch(first, stop-1, "created", count_only=True)
            canceled = await wms.fetch(first, stop-1, "created", count_only=True, canceled=True)
            if total is None or canceled is None or not 0 <= canceled <= total:
                raise ValueError("Invalid WMS creation totals")
            checked = int(time())
            history[day] = dict(cutoff=stop, upstream=total, upstream_canceled=canceled,
                                checked=checked, attempted=int(now), failed=0)
        except Exception as exc:
            error = exc
            history.setdefault(day, {}).update(attempted=int(now), failed=1)
    today = days[0].date().isoformat()
    cutoff = history.get(today, {}).get("cutoff") or min(cursor, int(now // 60 - 1) * 60000)
    cutoff = max(cutoff, int(days[0].timestamp())*1000)
    counts = _counts(days, cutoff)
    if checked and counts.get(day, (0, 0, 0))[1] < canceled <= wms.MAX_ORDERS:
        # Only refresh known, unshipped orders, never infer cancellation from absence.
        try:
            records = await wms.fetch(first, stop-1, "created", canceled=True)
            if records and len(records) == canceled:
                with closing(core.duck()) as db:
                    pending = set(db.execute("""SELECT 履约单号,平台,仓库,创建时间 FROM fct_order o
                        WHERE 创建时间>=? AND 创建时间<? AND 签出时间 IS NULL AND 签收时间 IS NULL
                          AND 已签收=0 AND 状态 IS DISTINCT FROM '已取消'
                          AND 履约单号 IN (SELECT unnest(?::VARCHAR[]))""",
                        [wms.local_time(first), wms.local_time(stop), [r["performOrderNo"] for r in records]]).fetchall())
                changed = [r for r in records if r["performOrderState"] == "CANCELED" and
                           (r["performOrderNo"], r["platCode"], r["warehouseCode"], wms.local_time(r["createTime"])) in pending]
                if changed:
                    commit(changed, "hub-wms-integrity")
                    counts = _counts(days, cutoff)
        except Exception as exc:
            # The counts are still useful when the targeted correction needs retrying.
            history[day]["failed"] = 1
            error = exc
    rows = []
    mismatch = 0
    for date in days:
        key = date.date().isoformat()
        limit = cutoff if key == today else int(date.timestamp() + 86400)*1000
        row = history.get(key, {})
        local, void, pending = counts.get(key, (0, 0, 0))
        # Never compare yesterday's partial snapshot to today's full-day local count.
        same = row.get("cutoff") == limit and row.get("checked")
        upstream = row["upstream"] if same else None
        removed = row["upstream_canceled"] if same else None
        if same and (upstream != local or removed != void):
            mismatch += 1
        rows.append((key,limit,local,void,pending,upstream,removed,row.get("checked") if same else None,
                     row.get("failed",0),int(time())))
    with core.ops() as db:
        db.execute("BEGIN IMMEDIATE")
        if choice:
            r = history[day]
            db.execute("""INSERT OR REPLACE INTO hub_creation_check
                (day,cutoff,upstream,upstream_canceled,checked,attempted,failed) VALUES(?,?,?,?,?,?,?)""",
                (day, r.get("cutoff"), r.get("upstream"), r.get("upstream_canceled"),
                 r.get("checked"), r["attempted"], r["failed"]))
        db.execute("DELETE FROM hub_creation_check WHERE day<?", (rows[-1][0],))
        db.execute("""CREATE TABLE IF NOT EXISTS hub_creation_summary(
            day TEXT PRIMARY KEY, cutoff INTEGER, total INTEGER, canceled INTEGER, pending INTEGER,
            upstream INTEGER, upstreamCanceled INTEGER, checked INTEGER, failed INTEGER, updated INTEGER)""")
        db.execute("DELETE FROM hub_creation_summary")
        db.executemany("INSERT INTO hub_creation_summary VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    if error:
        raise error
    return {"read": total if checked else 0, "mismatch": mismatch}
