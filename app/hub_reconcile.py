"""Daily cross-check of local data. Retain counts and dates only."""
from contextlib import closing
from datetime import date, timedelta
import json
import sqlite3
from time import time

from . import core, tracking_freshness


def latest():
    with core.ops() as ops:
        try:
            row = ops.execute("SELECT body FROM hub_reconcile WHERE id=1").fetchone()
            return json.loads(row[0]) if row else None
        except (sqlite3.OperationalError, ValueError):
            return None


def gaps(values):
    days = {date.fromisoformat(value) for value in values if value}
    if not days:
        return []
    first = min(days)
    return [str(first + timedelta(i)) for i in range((max(days)-first).days)
            if first + timedelta(i) not in days]


def run():
    with core.ops() as ops:
        stock = gaps(r[0] for r in ops.execute("SELECT DISTINCT day FROM winit_stock"))
        fees = gaps(r[0] for r in ops.execute("SELECT DISTINCT substr(charged_at,1,10) FROM winit_fee"))
        retry = []
        if ops.execute("SELECT 1 FROM sqlite_master WHERE name='hub_fee_retry'").fetchone():
            retry = [r[0] for r in ops.execute("SELECT day FROM hub_fee_retry ORDER BY day")]
    with closing(core.duck()) as db:
        mismatches = db.execute("""
            SELECT count(*) FROM fct_order o FULL JOIN (
                SELECT 履约单号,count(*) n,sum(try_cast(数量 AS BIGINT)) units
                FROM 履约单明细 GROUP BY 1
            ) d USING (履约单号)
            WHERE d.n IS DISTINCT FROM o.明细行数 OR d.units IS DISTINCT FROM o.件数
        """).fetchone()[0]
        anomalies, supported = db.execute("""
            SELECT count(*),count(*) FILTER (WHERE a.妥投统计来源='17TRACK')
            FROM fct_order o LEFT JOIN fct_analytics a USING (履约单号) WHERE o.WMS签收异常
        """).fetchone()
        alerts = set(db.execute("SELECT 履约单号,规则 FROM fct_alert").fetchall())
        with core.ops() as ops:
            mirror = set(map(tuple, ops.execute("SELECT order_no,rule FROM alerts")))
        diff = len(alerts ^ mirror)
        historical = db.execute(tracking_freshness.scope(db, historical=True) + """
            SELECT count(DISTINCT number) FROM scope
            WHERE checked_at IS NULL OR checked_at<=now-INTERVAL '7 days'
        """).fetchone()[0]
    report = dict(at=int(time()), items=mismatches, alerts=diff, anomalies=anomalies, supported=supported,
                  historical=historical, stock=stock, fees=fees, retry=retry)
    with core.ops() as ops:
        ops.execute("CREATE TABLE IF NOT EXISTS hub_reconcile(id INTEGER PRIMARY KEY, body TEXT)")
        ops.execute("INSERT OR REPLACE INTO hub_reconcile VALUES(1,?)", (json.dumps(report),))
    return {"processed": 6, "differences": mismatches + diff + len(retry) + len(stock) + len(fees)}
