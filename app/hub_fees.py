"""Private, dated first-page cache for the hub. Never publish to an edge service."""
import asyncio
from contextlib import closing, contextmanager
import json
import logging
import sqlite3
from time import time

import duckdb
from fastapi.encoders import jsonable_encoder

from . import core, billing_worker, fee_snapshot


def read(max_age=1200):
    try:
        with core.ops() as db:
            row = db.execute("SELECT at,body FROM hub_fee_home WHERE id=1").fetchone()
        if row and 0 <= time()-row[0] <= max_age:
            return json.loads(row[1])
    except (sqlite3.Error, ValueError):
        pass
    return None


def ranges():
    with core.ops() as db:
        return [dict(row) for row in db.execute("""
            SELECT 'winit' source,substr(min(charged_at),1,10) first_day,
                substr(max(charged_at),1,10) last_day FROM winit_fee
            UNION ALL SELECT source,substr(min(charged_at),1,10),substr(max(charged_at),1,10)
                FROM fulfillment_fee_ledger GROUP BY source
        """) if row["first_day"]]


def prepare():
    from . import fulfillment_costs as fc
    # One background process builds the association snapshot before the overview.
    fee_snapshot.refresh()
    revision = fc.fee_revision()
    if not revision:
        return
    at = int(time())
    report = fc.warm_default_report(revision)
    if not report or report.get("status") != "ready":
        return
    payload = {**report, "feeSnapshotAt":core.now_iso(), "billingRanges":ranges()}
    body = json.dumps(jsonable_encoder(payload), ensure_ascii=False, allow_nan=False)
    with core.ops() as db:
        db.execute("CREATE TABLE IF NOT EXISTS hub_fee_home(id INTEGER PRIMARY KEY,at INTEGER,body TEXT)")
        db.execute("INSERT OR REPLACE INTO hub_fee_home VALUES(1,?,?)", (at,body))


async def maintain():
    await asyncio.sleep(2)
    while True:
        try:
            if not await asyncio.to_thread(read, 300):
                await asyncio.to_thread(billing_worker.run, "中枢费用首页", prepare)
        except Exception as exc:
            logging.getLogger("uvicorn.error").warning("Fee preview unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(60)


@contextmanager
def reader():
    if not core.managed_hub_site():
        with closing(core.duck()) as db:
            yield db
        return
    # Materialise the cohort in memory, then detach the live database before
    # the much longer aggregation over millions of ledger rows.
    with closing(duckdb.connect(":memory:", config={"threads": 2, "memory_limit": "2GB"})) as db:
        path = core.DUCK_DB.as_posix().replace("'", "''")
        for attempt in range(30):
            try:
                db.execute(f"ATTACH '{path}' AS live_facts (READ_ONLY)")
                break
            except duckdb.IOException as exc:
                if attempt == 29 or "lock" not in str(exc).lower():
                    raise
                from time import sleep
                sleep(.4)
        db.execute("USE live_facts")
        yield db
