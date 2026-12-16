"""Enrich cancellation confirmations in the background without copying delivery payloads."""
from contextlib import closing
from collections import Counter
from datetime import datetime
from time import time

from . import core, wms_fulfillment as wms
from .hub_writer import facts_writer

BATCH = 50
TABLE = """CREATE TABLE IF NOT EXISTS hub_delivery_cancel_check(
    number VARCHAR PRIMARY KEY, created TIMESTAMP, delivery_id VARCHAR,
    updated TIMESTAMP, checked TIMESTAMP)"""


def candidates(db):
    lookup = "hub_delivery_cancel_check" if core.columns(db, "hub_delivery_cancel_check") else """(
        SELECT NULL::VARCHAR AS number, NULL::VARCHAR AS delivery_id, NULL::TIMESTAMP AS created,
            NULL::TIMESTAMP AS updated, NULL::TIMESTAMP AS checked WHERE FALSE)"""
    return db.execute(f"""SELECT 履约单号,出库单号,平台,仓库,创建时间
        FROM fct_order o LEFT JOIN {lookup} h ON h.number=o.履约单号
            AND h.created=o.创建时间 AND h.delivery_id=o.出库单号
        WHERE o.状态='已取消' AND nullif(trim(o.出库单号),'') IS NOT NULL
            AND h.updated IS NULL AND (h.checked IS NULL OR
                (o.创建时间>=timezone('Asia/Shanghai',current_timestamp)-INTERVAL '30 days'
                AND h.checked<timezone('Asia/Shanghai',current_timestamp)-INTERVAL '1 day'))
        ORDER BY h.checked NULLS FIRST, 创建时间 DESC, 履约单号 LIMIT ?""", [BATCH]).fetchall()


def validated(scope, records, now):
    expected = {r[:4]: r[4] for r in scope}
    counts = Counter(r[1] for r in records)
    clocks = {}
    for number, delivery, platform, warehouse, state, value in records:
        key = (number, delivery, platform, warehouse)
        if state != 'CANCELED' or key not in expected or counts[delivery] != 1:
            continue
        try:
            stamp = wms.local_time(value)
        except (ValueError, TypeError, OSError, OverflowError):
            continue
        if stamp and expected[key] <= stamp <= now:
            clocks[key] = stamp
    return [(r[0],r[4],r[1],clocks.get(r[:4]),now) for r in scope]


async def supplement():
    with closing(core.duck()) as db:
        scope = candidates(db)
    if not scope:
        return 0
    numbers = list(dict.fromkeys(row[1] for row in scope))
    result = await wms.fetch(0, 0, delivery_numbers=numbers)
    rows = validated(scope, result, datetime.fromtimestamp(time(), wms.BEIJING).replace(tzinfo=None))
    with facts_writer() as db:
        db.begin()
        db.execute(TABLE)
        db.execute("""INSERT OR REPLACE INTO hub_delivery_cancel_check
            WITH batch AS (SELECT unnest(?::VARCHAR[]) AS number, unnest(?::TIMESTAMP[]) AS created,
                unnest(?::VARCHAR[]) AS delivery_id, unnest(?::TIMESTAMP[]) AS updated,
                unnest(?::TIMESTAMP[]) AS checked)
            SELECT b.* FROM batch b JOIN fct_order o ON o.履约单号=b.number
                AND o.出库单号=b.delivery_id AND o.创建时间=b.created WHERE o.状态='已取消'
        """, list(zip(*rows)))
        db.commit()
    return len(rows)
