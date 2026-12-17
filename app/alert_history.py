"""Persist ended alert occurrences independently of the latest rules calculation."""

import calendar
from datetime import datetime, timedelta, timezone

from .rules import visible_alerts

AUTO = "系统自动归档"
AUTO_USER = "hub-auto-archive"


def marked_orders(db):
    """Count each fulfillment ever flagged once, across all carriers and resolutions."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    queries = [f"SELECT order_no FROM {table} WHERE order_no IS NOT NULL"
               for table in ("alerts", "alert_history") if table in tables]
    if not queries:
        return []
    sql = "SELECT DISTINCT order_no FROM (" + " UNION ALL ".join(queries) + ")"
    return [r[0] for r in db.execute(sql)]


def cutoff(today):
    index = today.year * 12 + today.month - 1 - 5
    year, month = divmod(index, 12)
    return today.replace(year=year, month=month+1, day=min(today.day, calendar.monthrange(year,month+1)[1]))


def archive_old(db, *, incoming=False, clock=None):
    """Keep manual decisions and explicit reopenings. No updates to original alert evidence."""
    now = clock or datetime.now(timezone.utc)
    day = now.astimezone(timezone(timedelta(hours=8))).date()
    if not incoming:
        db.execute("CREATE TABLE IF NOT EXISTS hub_archive_day(day TEXT PRIMARY KEY, archived INTEGER)")
        if db.execute("SELECT 1 FROM hub_archive_day WHERE day=?", (day.isoformat(),)).fetchone():
            return 0
    source = "next_alerts" if incoming else "alerts"
    changed = db.execute(f"""
        INSERT OR IGNORE INTO alert_state(order_no,rule,status,note,updated_at,updated_by,handler_name)
        SELECT order_no,rule,'archived','出库超过 5 个月，自动归档，保留异常记录',?,?,?
        FROM {source}
        WHERE date(coalesce(nullif(shipped_date,''),shipped_at)) < ?
    """, (now.isoformat(),AUTO_USER,AUTO,cutoff(day).isoformat())).rowcount
    if not incoming:
        db.execute("INSERT OR IGNORE INTO hub_archive_day VALUES(?,?)", (day.isoformat(),changed))
    return changed


def archive_exclusion(con):
    """Only exclude archived cases older than the polling window, never recent ones."""
    from . import core
    if not core.managed_hub_site():
        return ""
    with core.ops() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='alert_state'").fetchone():
            return ""
        numbers = [r[0] for r in db.execute("SELECT DISTINCT order_no FROM alert_state WHERE status='archived'")]
    con.execute("CREATE OR REPLACE TEMP TABLE hub_archived AS SELECT unnest(?::VARCHAR[]) AS no", [numbers])
    from .tracking_freshness import OLDEST_DISPATCH
    return f"""AND (o.签出时间>={OLDEST_DISPATCH}
                OR NOT EXISTS (SELECT 1 FROM hub_archived WHERE no=o.履约单号))"""


PENDING_STATES = "('open','claimed','handling')"
FINAL_STATES = "('resolved','archived')"
HANDLER = """coalesce(nullif(s.handler_name,''), CASE WHEN s.updated_by='open-test'
                THEN '开放测试（未记录姓名）' ELSE s.updated_by END)"""
HISTORY_METADATA = "state, handled_by, handle_at, handle_note, cleared_at"
ALERT_FIELDS = (
    "order_no", "rule", "rule_cn", "category", "level", "is_main", "evidence", "days",
    "order_status", "carrier", "warehouse", "country", "tracking_no", "track_status", "track_sub",
    "created_date", "created_at", "shipped_date", "shipped_at", "paid_at", "current_channel", "platform_code",
    "customer_order_no", "platform_order_no", "last_mile", "base_date", "synced_at", "first_seen_at",
)
HISTORY_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS alert_history AS
       SELECT a.*, CAST(NULL AS TEXT) AS state, CAST(NULL AS TEXT) AS handled_by,
              CAST(NULL AS TEXT) AS handle_at, CAST(NULL AS TEXT) AS handle_note,
              CAST(NULL AS TEXT) AS cleared_at FROM alerts a WHERE 0""",
    "CREATE INDEX IF NOT EXISTS ix_alert_history_order ON alert_history(order_no)",
    "CREATE INDEX IF NOT EXISTS ix_alert_history_state ON alert_history(state, handle_at)",
)


def ensure_schema(db):
    for table, name in (("alerts", "first_seen_at"), ("alert_state", "handler_name")):
        if name not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT")
    for statement in HISTORY_SCHEMA:
        db.execute(statement)
    history_fields = {row[1] for row in db.execute("PRAGMA table_info(alert_history)")}
    for field in ALERT_FIELDS:
        if field not in history_fields:
            db.execute(f"ALTER TABLE alert_history ADD COLUMN {field} TEXT")


def alert_fields(alias):
    return ", ".join(f"{alias}.{field}" for field in ALERT_FIELDS)


def current_rows():
    return f"""SELECT {alert_fields('a')}, coalesce(s.status,'open') AS state, {HANDLER} AS handled_by,
                      s.updated_at AS handle_at, s.note AS handle_note, NULL AS cleared_at,
                      1 AS is_current, NULL AS history_id
               FROM alerts a LEFT JOIN alert_state s USING (order_no, rule)"""


def all_rows():
    return f"""{current_rows()} UNION ALL
               SELECT {alert_fields('h')}, {HISTORY_METADATA}, 0, h.rowid FROM alert_history h"""


def resolved_for_orders(db, order_numbers=None, *, manual_only=False):
    if order_numbers is not None and not order_numbers:
        return {}
    scope = ""
    if order_numbers is not None:
        slots = ",".join("?" for _ in order_numbers)
        scope = f" AND order_no IN ({slots})"
    states = "('resolved')" if manual_only else "('resolved','recovered')"
    rows = db.execute(f"""
        WITH ranked AS (
            SELECT order_no, rule_cn, rule, state, handled_by, handle_at, count(*) OVER by_order AS total,
                   row_number() OVER (by_order ORDER BY coalesce(handle_at,cleared_at,synced_at)
                       DESC NULLS LAST, rule) AS choice
            FROM ({all_rows()})
            WHERE state IN {states} AND {visible_alerts()}{scope}
            WINDOW by_order AS (PARTITION BY order_no)
        )
        SELECT order_no,rule_cn,rule,state,handled_by,handle_at,total FROM ranked WHERE choice=1
    """, order_numbers or ())
    return {row["order_no"]: dict(row) for row in rows}


def carry_history(db, now, *, scoped=False):
    """Copy rules that cleared and preserve the first observation of continuing rules."""
    db.execute(f"""
        INSERT INTO alert_history ({', '.join(ALERT_FIELDS)}, {HISTORY_METADATA})
        SELECT {alert_fields('a')}, CASE WHEN s.status IN {FINAL_STATES} THEN s.status ELSE 'recovered' END,
               CASE WHEN s.status IN {FINAL_STATES} THEN {HANDLER} END,
               CASE WHEN s.status IN {FINAL_STATES} THEN s.updated_at END, s.note, ?
        FROM alerts a LEFT JOIN alert_state s USING (order_no, rule)
        WHERE {"a.order_no IN (SELECT order_no FROM alert_scope) AND" if scoped else ""}
              NOT EXISTS (SELECT 1 FROM next_alerts n WHERE n.order_no=a.order_no AND n.rule=a.rule)
    """, [now])
    db.execute(f"""
        DELETE FROM alert_state AS s
        WHERE {"s.order_no IN (SELECT order_no FROM alert_scope) AND" if scoped else ""} EXISTS (
            SELECT 1 FROM alerts a WHERE a.order_no=s.order_no AND a.rule=s.rule
        ) AND NOT EXISTS (
            SELECT 1 FROM next_alerts n WHERE n.order_no=s.order_no AND n.rule=s.rule
        )
    """)
    db.execute("""
        UPDATE next_alerts AS n SET first_seen_at=coalesce(
            (SELECT coalesce(a.first_seen_at,a.synced_at) FROM alerts a
             WHERE a.order_no=n.order_no AND a.rule=n.rule), n.synced_at)
    """)
