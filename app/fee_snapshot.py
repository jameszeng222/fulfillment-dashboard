"""Build a rebuildable, columnar copy of billing associations outside the request path."""
import asyncio
import logging
import re
import sqlite3
from uuid import uuid4

import duckdb

from . import billing_worker, core


LOG = logging.getLogger(__name__)
BILLING_REVISIONS = {
    "fee_snapshot_revision": ("winit_fee", "winit_package"),
    "fee_ledger_revision": ("fulfillment_fee_ledger",),
}


def init_revision(db):
    for version_table, tables in BILLING_REVISIONS.items():
        db.execute(f"""CREATE TABLE IF NOT EXISTS {version_table} (
            id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL
        )""")
        db.execute(f"INSERT OR IGNORE INTO {version_table} VALUES (1,lower(hex(randomblob(16))))")
        for table in tables:
            for action in ("INSERT", "UPDATE", "DELETE"):
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS fee_version_{table}_{action}
                    AFTER {action} ON {table} BEGIN
                        UPDATE {version_table} SET token=lower(hex(randomblob(16))) WHERE id=1;
                    END""")


def revisions():
    try:
        with core.ops() as db:
            row = db.execute("""SELECT w.token, l.token FROM fee_snapshot_revision w
                JOIN fee_ledger_revision l USING (id) WHERE w.id=1""").fetchone()
    except sqlite3.Error:
        return None
    return tuple(row) if row and all(re.fullmatch(r"[0-9a-f]{32}", token) for token in row) else None


def snapshot_path(token):
    return core.OPS_DB.with_name(f".fulfillment-fees-v2-{token}.duckdb")


def package_aliases(source):
    """Different non-empty billing number. Require one exact document/package pair both ways."""
    return f"""
        WITH orphans AS MATERIALIZED (
            SELECT f.tracking AS original,min(f.outbound) AS outbound,min(f.package) AS package
            FROM {source}.winit_fee f ANTI JOIN {source}.winit_package p USING(tracking)
            WHERE f.tracking<>''
            GROUP BY f.tracking HAVING min(f.outbound)=max(f.outbound) AND min(f.outbound)<>''
                AND min(f.package)=max(f.package) AND min(f.package)<>''
        ), links AS (
            SELECT o.original,o.outbound,o.package,min(p.tracking) AS target
            FROM orphans o JOIN {source}.winit_package p USING(outbound,package)
            GROUP BY o.original,o.outbound,o.package
            HAVING count(*)=1 AND min(p.tracking)<>''
        )
        SELECT a.* FROM (
            SELECT * FROM links QUALIFY count(*) OVER (PARTITION BY target)=1
        ) a
        ANTI JOIN {source}.winit_package p ON p.tracking=a.target AND p.outbound<>a.outbound
        ANTI JOIN {source}.winit_fee x ON x.tracking=a.target AND x.outbound<>'' AND x.outbound<>a.outbound"""


def associate_winit(source, *, scoped=False):
    columns = ",k.order_no,k.channel,k.order_day,k.waybill,k.warehouse,k.platform" if scoped else ""
    direct = "JOIN fee_orders_by_tracking k USING (tracking) WHERE k.winit" if scoped else "WHERE f.tracking<>''"
    fallback = "JOIN fee_orders_by_tracking k ON k.tracking=p.tracking WHERE k.winit" if scoped else ""
    return f"""
        WITH missing AS MATERIALIZED (SELECT * FROM {source}.winit_fee WHERE tracking=''),
        packages AS (
            SELECT outbound,package,min(tracking) AS tracking
            FROM {source}.winit_package SEMI JOIN missing USING (outbound)
            GROUP BY GROUPING SETS ((outbound,package),(outbound))
            HAVING count(DISTINCT tracking)=1 AND min(tracking)<>''
                AND (grouping(package)=0 OR count(DISTINCT package)=1)
        ), candidates AS (
            SELECT f.*{columns} FROM {source}.winit_fee f {direct}
            UNION ALL
            SELECT f.* REPLACE (p.tracking AS tracking){columns}
            FROM missing f JOIN packages p ON f.outbound=p.outbound AND nullif(f.package,'') IS NOT DISTINCT FROM p.package
            {fallback}
        ), documents AS (
            SELECT tracking,min(outbound) FILTER (WHERE outbound<>'') AS first,
                max(outbound) FILTER (WHERE outbound<>'') AS last
            FROM candidates GROUP BY tracking
        ), known AS (
            SELECT tracking,min(outbound) AS first,max(outbound) AS last
            FROM {source}.winit_package SEMI JOIN documents USING (tracking) GROUP BY tracking
        )
        SELECT f.* FROM candidates f JOIN documents d USING (tracking) LEFT JOIN known p USING (tracking)
        WHERE d.first IS NOT DISTINCT FROM d.last
            AND (p.first IS NULL OR (p.first=p.last AND (d.first IS NULL OR d.first=p.first)))"""


def refresh():
    versions = revisions()
    if versions is None:
        with core.ops() as db:
            init_revision(db)
        versions = revisions()
        if versions is None:
            return
    token = versions[0]
    destination = snapshot_path(token)
    if not destination.is_file():
        temporary = destination.with_name(f".building-fees-{uuid4().hex}.duckdb")
        source = core.OPS_DB.as_posix().replace("'", "''")
        try:
            with duckdb.connect(str(temporary), config={"threads": 1, "memory_limit":"1152MB", "preserve_insertion_order": False}) as con:
                con.execute(f"ATTACH '{source}' AS billing (TYPE sqlite, READ_ONLY)")
                con.execute("CREATE TABLE winit_aliases AS " + package_aliases("billing"))
                con.execute("CREATE TABLE winit_resolved AS " + associate_winit("billing"))
            current = revisions()
            if not current or token != current[0]:
                return
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    for previous in destination.parent.glob(".fulfillment-fees-v2-*.duckdb"):
        if previous != destination:
            try:
                previous.unlink()
            except OSError:
                # Windows retains the previous file while a request is reading it.
                pass


async def maintain():
    delay = 5
    while True:
        await asyncio.sleep(delay)
        delay = 45
        try:
            await asyncio.to_thread(billing_worker.run, "费用关联快照", refresh)
        except (billing_worker.BillingWorkerUnavailable, duckdb.Error, OSError, sqlite3.Error) as error:
            LOG.warning("费用关联快照更新失败 (%s)", type(error).__name__)
