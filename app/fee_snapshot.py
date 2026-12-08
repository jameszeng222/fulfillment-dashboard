"""Build a rebuildable, columnar copy of billing associations outside the request path."""
import asyncio
import logging
import re
import sqlite3
from uuid import uuid4

import duckdb

from . import core


LOG = logging.getLogger(__name__)
BILLING_TABLES = ("winit_fee", "winit_package")


def init_revision(db):
    db.execute("""CREATE TABLE IF NOT EXISTS fee_snapshot_revision (
        id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL
    )""")
    db.execute("INSERT OR IGNORE INTO fee_snapshot_revision VALUES (1,lower(hex(randomblob(16))))")
    for table in BILLING_TABLES:
        for action in ("INSERT", "UPDATE", "DELETE"):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS fee_version_{table}_{action}
                AFTER {action} ON {table} BEGIN
                    UPDATE fee_snapshot_revision SET token=lower(hex(randomblob(16))) WHERE id=1;
                END""")


def revision():
    try:
        with core.ops() as db:
            row = db.execute("SELECT token FROM fee_snapshot_revision WHERE id=1").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row and re.fullmatch(r"[0-9a-f]{32}", row[0]) else None


def snapshot_path(token):
    return core.OPS_DB.with_name(f".fulfillment-fees-v1-{token}.duckdb")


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
    token = revision()
    if token is None:
        with core.ops() as db:
            init_revision(db)
        token = revision()
        if token is None:
            return
    destination = snapshot_path(token)
    if not destination.is_file():
        temporary = destination.with_name(f".building-fees-{uuid4().hex}.duckdb")
        source = core.OPS_DB.as_posix().replace("'", "''")
        try:
            with duckdb.connect(str(temporary), config={"threads": 4}) as con:
                con.execute(f"ATTACH '{source}' AS billing (TYPE sqlite, READ_ONLY)")
                con.execute("CREATE TABLE winit_resolved AS " + associate_winit("billing"))
            if token != revision():
                return
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    for previous in destination.parent.glob(".fulfillment-fees-v1-*.duckdb"):
        if previous != destination:
            try:
                previous.unlink()
            except OSError:
                # Windows retains the previous file while a request is reading it.
                pass


async def maintain():
    while True:
        await asyncio.sleep(45)
        try:
            await asyncio.to_thread(refresh)
        except (duckdb.Error, OSError, sqlite3.Error) as error:
            LOG.warning("费用关联快照更新失败 (%s)", type(error).__name__)
