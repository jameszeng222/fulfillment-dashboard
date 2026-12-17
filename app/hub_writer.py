"""Serialize hub writers across processes without locking the operational database."""
from contextlib import contextmanager, closing
import sqlite3
import time

import duckdb

from . import core, hub_priority
from .ops_gateway import GatewayError


@contextmanager
def exclusive(name):
    timeout = {"hub-wms": 0, "hub-facts": 60}.get(name, 30)
    with closing(sqlite3.connect(core.OPS_DB.with_name(name + ".lock.db"), timeout=timeout)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            raise GatewayError("SYNC_BUSY", "同步任务正在运行，请稍后重试。", 409) from exc
        yield


@contextmanager
def facts_writer():
    with hub_priority.write_turn(), exclusive("hub-facts"):
        for attempt in range(50):
            try:
                db = duckdb.connect(str(core.DUCK_DB), config={"threads": 2, "memory_limit": "768MB"})
                break
            except (duckdb.IOException, duckdb.ConnectionException) as exc:
                if not any(key in str(exc).lower() for key in ("lock", "different configuration")):
                    raise
                if attempt == 49:
                    raise GatewayError("WMS_DB_BUSY", "履约库暂时正忙，请稍后重试。", 409) from None
                time.sleep(min(.15 * (attempt + 1), .75))
        with closing(db):
            yield db


def queue_alerts(db, source):
    if source not in ("in_orders", "carrier_scope"):
        raise ValueError("Unexpected change set")
    db.execute("CREATE TABLE IF NOT EXISTS hub_alert_queue(履约单号 VARCHAR PRIMARY KEY)")
    db.execute(f"INSERT OR IGNORE INTO hub_alert_queue SELECT DISTINCT 履约单号 FROM {source}")


def refresh_alerts():
    result = _refresh_queue()
    from . import alert_history
    if core.managed_hub_site():
        with core.ops() as ops:
            archived = alert_history.archive_old(ops)
            if archived:
                print("Archived aging alerts", archived)
    return result


def _refresh_queue():
    import alerts
    from . import rules
    with facts_writer() as db, core.ops() as ops:
        if not core.columns(db, "hub_alert_queue"):
            return {"processed": 0}
        db.begin()
        db.execute("CREATE TEMP TABLE alert_scope AS SELECT * FROM hub_alert_queue ORDER BY 履约单号 LIMIT 4000")
        size = db.execute("SELECT count(*) FROM alert_scope").fetchone()[0]
        if not size:
            db.rollback()
            return {"processed": 0}
        hits, _ = alerts.calculate(db, None, *rules.load_settings(ops), scoped=True)
        for table in ("fct_alert", "fct_order_alert"):
            db.execute(f"DELETE FROM {table} WHERE 履约单号 IN (SELECT 履约单号 FROM alert_scope)")
        db.execute("INSERT INTO fct_alert BY NAME SELECT * FROM computed_alerts")
        db.execute("""
            INSERT INTO fct_order_alert BY NAME SELECT 履约单号,
                any_value(规则) FILTER (WHERE 是否主预警) AS 主预警规则,
                any_value(规则中文) FILTER (WHERE 是否主预警) AS 主预警名称,
                any_value(级别) FILTER (WHERE 是否主预警) AS 主预警级别,
                count(*) AS 预警数 FROM computed_alerts GROUP BY 1
        """)
        ops.execute("BEGIN IMMEDIATE")
        if alerts.update_alert_mirror(db, ops, scoped=True) != hits:
            raise ValueError("Alert count mismatch")
        db.execute("DELETE FROM hub_alert_queue WHERE 履约单号 IN (SELECT 履约单号 FROM alert_scope)")
        # If the facts commit fails the queue survives, so the mirror is replayed.
        ops.commit()
        db.commit()
        return {"processed": size, "hits": hits}


def refresh_scans(db, scope):
    from .channel_timing import online_scan_join
    from .regional_pickup import build_pickups

    if scope not in ("carrier_scope", "in_orders"):
        raise ValueError("Unexpected change set")
    build_pickups(db, scope)
    scans = online_scan_join(db, scope=scope)
    db.execute(f"""
        UPDATE fct_analytics a SET analytics_pickup=coalesce(p.pickup,a.analytics_pickup),
            analytics_online=least(scan.start_at,a.analytics_online)
        FROM {scope} o LEFT JOIN regional_pickups p USING (履约单号) {scans}
        WHERE o.履约单号=a.履约单号
    """)
