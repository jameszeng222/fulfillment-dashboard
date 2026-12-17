"""Private, dated first-page cache for the hub. Never publish to an edge service."""
import asyncio
from contextlib import closing, contextmanager
import json
import logging
from pathlib import Path
import sqlite3
import re
from threading import Lock
from uuid import uuid4
from time import time

import duckdb
from fastapi.encoders import jsonable_encoder

from . import core, billing_worker, fee_snapshot


def read(max_age=1200):
    try:
        with core.ops() as db:
            row = db.execute("SELECT at,body FROM hub_fee_home WHERE id=1").fetchone()
        if row and 0 <= time()-row[0] <= max_age:
            body = json.loads(row[1])
            return body if body.get("associationVersion") == 2 else None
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


_filter_lock = Lock()


def filter_path(token):
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("invalid fee generation")
    return core.OPS_DB.with_name(f".hub-fee-filters-{token}.duckdb")


@contextmanager
def filter_reader(token):
    # Only native DuckDB tables here. Live SQLite imports stay in the isolated billing worker.
    path = filter_path(token)
    with _filter_lock, closing(duckdb.connect(":memory:", config={
            "threads":1, "memory_limit":"512MB", "preserve_insertion_order":False})) as con:
        filename = path.as_posix().replace("'", "''")
        con.execute(f"ATTACH '{filename}' AS published (READ_ONLY)")
        con.execute("USE published")
        yield con


def capture_orders(con, facts, path):
    # Capture WMS identifiers and filters on the same read connection as the fee join.
    filename = path.as_posix().replace("'", "''")
    con.execute(f"ATTACH '{filename}' AS publication")
    con.execute(f"""CREATE TABLE publication.orders AS SELECT
        履约单号,快递单号,单号归一,订单号,平台订单号,出库单号,仓库,平台,物流商,当前渠道,
        C端承运商,目的国,创建时间,创建日期,创建月份,支付时间,签出时间
        FROM {facts}""")
    con.execute("""CREATE TABLE publication.履约单明细 AS SELECT 履约单号,快递单号
        FROM 履约单明细 WHERE 快递单号 IS NOT NULL""")


def capture_lines(con):
    con.execute("""CREATE TABLE publication.lines AS SELECT source,id,order_no,outbound,package,
        charge,name,raw_amount,currency,charged_at,adjustment,billing_tracking FROM matched_fees""")
    con.execute("DETACH publication")
    # The home report and integrity card cover shipped orders only.
    con.execute("DELETE FROM scoped_orders WHERE order_day IS NULL")
    con.execute("DELETE FROM matched_fees WHERE order_day IS NULL")


def prepare():
    from . import fulfillment_costs as fc
    # One background process builds the association snapshot before the overview.
    fee_snapshot.refresh()
    revision = fc.fee_revision()
    if not revision:
        return
    token = uuid4().hex
    path = filter_path(token)
    started = core.now_iso()
    try:
        report = fc.warm_default_report(revision, publish=path)
        if not report or report.get("status") != "ready":
            raise ValueError("incomplete fee report")
        path.chmod(0o600)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    at = int(time())
    payload = {**report, "associationVersion":2, "feeSnapshotAt":started, "feeVersion":token, "billingRanges":ranges()}
    audit = payload.pop("_fee_integrity", None)
    body = json.dumps(jsonable_encoder(payload), ensure_ascii=False, allow_nan=False)
    with core.ops() as db:
        db.execute("CREATE TABLE IF NOT EXISTS hub_fee_home(id INTEGER PRIMARY KEY,at INTEGER,body TEXT)")
        db.execute("INSERT OR REPLACE INTO hub_fee_home VALUES(1,?,?)", (at,body))
        if audit is not None:
            db.execute("CREATE TABLE IF NOT EXISTS hub_fee_integrity(id INTEGER PRIMARY KEY,at INTEGER,body TEXT)")
            db.execute("INSERT OR REPLACE INTO hub_fee_integrity VALUES(1,?,?)", (at,json.dumps(audit)))

    # Publish via the home row only after the file has been closed successfully.
    # Keep earlier generations for paging through an already displayed report.
    for old in path.parent.glob(".hub-fee-filters-*.duckdb"):
        try:
            if old != path and at - old.stat().st_mtime > 2700:
                old.unlink()
        except OSError:
            pass


def memory_available(root=Path("/sys/fs/cgroup/memory"), groups=Path("/proc/self/cgroup")):
    """Defer background aggregation under pressure in the hub's shared cgroup."""
    try:
        for line in groups.read_text().splitlines():
            _, controllers, group = line.split(":",2)
            if "memory" not in controllers.split(","):
                continue
            folder = root / group.lstrip("/")
            if ".." in folder.parts:
                return True
            while folder != root and root in folder.parents:
                if (folder/"memory.limit_in_bytes").is_file():
                    limit = int((folder/"memory.limit_in_bytes").read_text())
                    values = dict(line.split() for line in (folder/"memory.stat").read_text().splitlines())
                    if limit - int(values["total_rss"]) < 2100 * 1024**2:
                        return False
                folder = folder.parent
    except (OSError, KeyError, ValueError):
        pass
    return True


async def maintain():
    await asyncio.sleep(2)
    while True:
        try:
            saved = await asyncio.to_thread(read, 720)
            if (not saved or not saved.get("feeVersion") or not filter_path(saved["feeVersion"]).is_file()) and await asyncio.to_thread(memory_available):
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
    with closing(duckdb.connect(":memory:", config={"threads": 1, "memory_limit": "1152MB", "preserve_insertion_order": False})) as db:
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


def latest_integrity():
    try:
        with core.ops() as db:
            row = db.execute("SELECT at,body FROM hub_fee_integrity WHERE id=1").fetchone()
        return {"at": row[0], "days": json.loads(row[1])} if row else None
    except (sqlite3.Error, ValueError):
        return None


def integrity(con):
    """Reuse the unfiltered shipment cohort and ledger in the single billing worker."""
    path = core.OPS_DB.as_posix().replace("'", "''")
    con.execute(f"ATTACH '{path}' AS evidence (TYPE sqlite, READ_ONLY)")
    try:
        # Count orders, not settlement lines. A billed order may have a zero net adjustment.
        con.execute("""CREATE TEMP TABLE coverage AS
            WITH cohort AS (
                SELECT order_no,order_day,tracking,'winit' AS source FROM scoped_orders WHERE winit
                UNION ALL SELECT order_no,order_day,tracking,'yunexpress' FROM scoped_orders WHERE yun
            ), paid AS (SELECT DISTINCT source,order_no FROM matched_fees WHERE source IN ('winit','yunexpress'))
            SELECT o.*,p.order_no IS NOT NULL AS paid,coalesce(r.occurrences,0) AS n,
                   a.safe IS TRUE AS redirected
            FROM cohort o LEFT JOIN paid p USING(source,order_no)
            LEFT JOIN fee_registry r USING(tracking)
            LEFT JOIN redirects a ON o.tracking=a.target AND o.source='winit'""")
        fields = ("day","source","shipped","matched","pending","missing","conflict","redirected")
        result = con.execute("""
            WITH wanted AS (SELECT tracking FROM coverage WHERE NOT paid AND source='winit' AND n=1),
            packages AS (SELECT tracking,min(outbound) AS doc,count(DISTINCT outbound) AS docs
                FROM evidence.winit_package SEMI JOIN wanted USING(tracking) GROUP BY tracking),
            billed_docs AS (SELECT DISTINCT outbound FROM evidence.winit_fee
                SEMI JOIN packages ON outbound=doc),
            billed_numbers AS (SELECT DISTINCT tracking FROM evidence.winit_fee SEMI JOIN wanted USING(tracking)),
            checked AS (SELECT cast(day AS DATE) AS checked_day FROM evidence.winit_sync_day
                        WHERE dataset='fees' AND rows IS NOT NULL),
            classified AS (
                SELECT o.*, CASE
                  WHEN paid THEN 'matched'
                  WHEN n<>1 THEN 'conflict'
                  WHEN source='yunexpress' THEN CASE WHEN y.status='pending' THEN 'pending'
                       WHEN y.status IS NULL THEN 'missing' ELSE 'conflict' END
                  WHEN docs>1 OR b.outbound IS NOT NULL OR f.tracking IS NOT NULL THEN 'conflict'
                  WHEN doc IS NULL OR checked_day IS NULL THEN 'missing'
                  ELSE 'pending' END AS state
                FROM coverage o LEFT JOIN packages p USING(tracking)
                LEFT JOIN billed_docs b ON b.outbound=p.doc
                LEFT JOIN billed_numbers f ON f.tracking=o.tracking
                LEFT JOIN checked ON checked_day=order_day
                LEFT JOIN evidence.yunexpress_fee_check y ON y.tracking=o.tracking
            )
            SELECT cast(order_day AS VARCHAR),source,count(*),countif(paid),countif(state='pending'),
                countif(state='missing'),countif(state='conflict'),countif(paid AND redirected)
            FROM classified GROUP BY 1,2 ORDER BY 1 DESC,2""").fetchall()
        return [dict(zip(fields, row)) for row in result]
    finally:
        con.execute("DETACH evidence")
        con.execute("DROP TABLE IF EXISTS coverage")
