"""Confirm post-dispatch completion separately from the warehouse queue."""
import asyncio
from contextlib import closing
from datetime import timedelta

from . import core, wms_fulfillment as wms


def candidates(now):
    with core.ops() as ops:
        ops.execute("""CREATE TABLE IF NOT EXISTS hub_completion_seen(
            number TEXT PRIMARY KEY, checked INTEGER NOT NULL)""")
        ops.execute("DELETE FROM hub_completion_seen WHERE checked<?", (now-14*86400,))
        seen = ops.execute("SELECT number,checked FROM hub_completion_seen").fetchall()
    with closing(core.duck()) as db:
        db.execute("""CREATE TEMP TABLE completed_checks AS
                   SELECT unnest(?::VARCHAR[]) n, unnest(?::BIGINT[]) checked""",
                   [[r[0] for r in seen], [r[1] for r in seen]])
        # Reserve capacity for each age group. A tracking delivery is a hint,
        # never evidence that the WMS order itself is completed.
        from .alert_history import archive_exclusion
        excluded = archive_exclusion(db)
        return db.execute(f"""WITH pool AS (
            SELECT o.履约单号, o.签出时间, r.checked,
              CASE WHEN o.签收北京时间 IS NOT NULL OR o.已签收=1 THEN 0
                   WHEN a.妥投统计来源='17TRACK' AND o.签出时间>=? - INTERVAL '30 days' THEN 1
                   WHEN o.签出时间>=? - INTERVAL '30 days' THEN 2 ELSE 3 END bucket
            FROM fct_order o LEFT JOIN fct_analytics a USING(履约单号)
            LEFT JOIN completed_checks r ON r.n=o.履约单号
            WHERE o.签出时间<=? AND coalesce(o.状态,'') NOT IN ('已完成','已取消') {excluded}
              AND (r.checked IS NULL OR r.checked<=?-CASE bucket
                WHEN 0 THEN 21600 WHEN 1 THEN 43200 WHEN 2 THEN 86400 ELSE 604800 END))
            SELECT 履约单号,签出时间 FROM pool
            ORDER BY row_number() OVER(PARTITION BY bucket ORDER BY checked NULLS FIRST,签出时间 DESC,履约单号)
                     / CASE bucket WHEN 0 THEN 2 WHEN 1 THEN 3 WHEN 2 THEN 3 ELSE 1 END, bucket
            LIMIT 120""", [wms.local_time(now*1000)]*3+[now]).fetchall()


async def supplement(now, commit):
    rows = sorted(candidates(now), key=lambda r: r[1])
    groups = []
    for row in rows:
        if not groups or len(groups[-1]) == wms.PAGE_SIZE or row[1]-groups[-1][0][1] > timedelta(days=28):
            groups.append([])
        groups[-1].append(row)

    async def read(group):
        def ms(date):
            return int(date.replace(tzinfo=wms.BEIJING).timestamp()*1000)
        numbers = [r[0] for r in group]
        records = await wms.fetch(ms(group[0][1])-60000, ms(group[-1][1])+60000, "shipped",
                                  numbers, partial_review=True, completed=True)
        if records is None or any(r["performOrderState"] != "SIGNED" or
                                  r["performOrderStateRemark"] != "已完成" or
                                  r["performOrderNo"] not in numbers for r in records):
            raise ValueError("Invalid completion response")
        return records

    checked = updated = 0
    for offset in range(0,len(groups),2):
        pair = groups[offset:offset+2]
        pages = await asyncio.gather(*(read(group) for group in pair))
        records = [item for page in pages for item in page]
        if records:
            updated += commit(records, "hub-completion")["updated"]
        with core.ops() as ops:
            ops.executemany("INSERT OR REPLACE INTO hub_completion_seen VALUES (?,?)",
                            [(n,now) for group in pair for n,_ in group])
        checked += sum(map(len,pair))
    return checked, updated
