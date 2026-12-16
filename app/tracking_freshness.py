"""Scope and audit records for regular 17TRACK verification."""
from contextlib import closing

from . import core, tracking_archive


TABLE = "trk_verification"
OLDEST_DISPATCH = "date_trunc('day', current_timestamp AT TIME ZONE 'Asia/Shanghai') - INTERVAL '5 months'"


def scope(con, with_followups=False, *, historical=False):
    dispatch = (f"o.签出时间 < {OLDEST_DISPATCH} AND o.已签收=0" if historical else
                f"o.签出时间 BETWEEN {OLDEST_DISPATCH} AND now")
    status, _, archive = tracking_archive.sources(con)
    checks = TABLE if core.columns(con, TABLE) else """(
        SELECT NULL::VARCHAR AS number, NULL::TIMESTAMP AS checked_at,
        NULL::TIMESTAMP AS verified_at, NULL::VARCHAR AS outcome WHERE FALSE
    )"""
    followup_join = "LEFT JOIN track_rule_followups f ON f.number=o.单号归一" if with_followups else ""
    followup = "f.number IS NOT NULL" if with_followups else "false"
    return f"""
        WITH clock AS (SELECT current_timestamp AT TIME ZONE 'Asia/Shanghai' AS now),
        scope AS (
            SELECT o.履约单号 AS order_no, o.单号归一 AS number,
                   o.物流商, o.C端承运商, o.签出时间 AS shipped_at,
                   t.carrier, t.最新事件时间 AS last_event, t.状态 AS last_status,
                   c.checked_at, c.verified_at, c.outcome, now,
                   {followup} AS followup,
                   o.签出时间 < date_trunc('day', now) - INTERVAL '3 months' AS older
            FROM fct_order o
            CROSS JOIN clock
            LEFT JOIN {status} t ON t.单号=o.单号归一
            LEFT JOIN {archive} h ON h.履约单号=o.履约单号 AND h.单号=o.单号归一
            LEFT JOIN {checks} c ON c.number=o.单号归一
            {followup_join}
            WHERE {core.active_order()} AND length(o.单号归一) BETWEEN 8 AND 50
              AND {dispatch}
              AND (o.签出时间>=date_trunc('day', now)-INTERVAL '3 months' OR o.已签收=0 OR {followup})
              AND ({followup} OR coalesce(t.状态,'')<>'Delivered' OR (
                   NOT (coalesce(h.事件数,0)>0 AND h.carrier IS NOT DISTINCT FROM t.carrier)
                   AND NOT EXISTS (
                       SELECT 1 FROM trk_event e WHERE e.单号=o.单号归一
                         AND (e.运输商代码=t.carrier OR e.运输商代码 IS NULL))))
            QUALIFY row_number() OVER (PARTITION BY o.履约单号
                       ORDER BY t.最新事件时间 DESC NULLS LAST, t.carrier)=1
        )
    """


def eligible_orders(con):
    return set(con.execute(scope(con) + "SELECT order_no, number FROM scope").fetchall())


def full_numbers(con):
    return [row[0] for row in con.execute(scope(con) + """
        SELECT number FROM scope GROUP BY number ORDER BY max(shipped_at) DESC, number
    """).fetchall()]


def candidates(con, limit, *, repair=False, numbers=None, historical=False, fill=False, stats=None, tiered=False):
    """Only the first regular batch may use spare slots for active shipments."""
    if fill and (repair or historical or numbers is not None):
        raise ValueError("Filling is only valid for regular polling")
    with_followups = not historical and not repair and numbers is None
    if with_followups:
        from .trajectory_rules import followup_numbers
        con.execute("CREATE OR REPLACE TEMP TABLE track_rule_followups AS SELECT unnest(?::VARCHAR[]) AS number",
                    [followup_numbers(con)])
    tiered = tiered and with_followups
    cadence = """WHEN last_status IN ('OutForDelivery','DeliveryFailure','Exception','AvailableForPickup')
                              AND outcome='verified' THEN INTERVAL '110 minutes'
                  WHEN shipped_at>=now-INTERVAL '14 days' AND outcome IN ('verified','empty','unmatched')
                              THEN INTERVAL '4 hours'
                  WHEN shipped_at<now-INTERVAL '30 days' AND outcome IN ('empty','unmatched','carrier_conflict')
                              THEN INTERVAL '24 hours'""" if tiered else ""
    priority = """CASE WHEN followup OR (checked_at IS NULL AND shipped_at>=now-INTERVAL '14 days')
                         OR (last_status IN ('OutForDelivery','DeliveryFailure','Exception','AvailableForPickup')
                             AND outcome='verified') THEN 0
                       WHEN shipped_at>=now-INTERVAL '14 days' THEN 1 ELSE 2 END""" if tiered else "0"
    due = "outcome='carrier_conflict'" if repair else f"""checked_at IS NULL OR checked_at <= now - CASE
              WHEN followup AND last_status='Delivered' AND last_event < now - INTERVAL '7 days 8 hours'
                  THEN INTERVAL '7 days'
              WHEN followup AND last_status='Delivered' THEN INTERVAL '12 hours'
              WHEN followup THEN INTERVAL '110 minutes' WHEN outcome='read_error' THEN INTERVAL '6 hours'
              {cadence}
              ELSE INTERVAL '12 hours' END"""
    if historical:
        due = "checked_at IS NULL OR checked_at<=now-INTERVAL '7 days'"
    args = []
    if numbers is not None:
        due = "number IN (SELECT unnest(?::VARCHAR[]))"
        args.append(numbers)
    extra = """OR (last_status IN ('InTransit','OutForDelivery','AvailableForPickup','PickUp','InfoReceived')
                    AND outcome='verified' AND checked_at<=now-INTERVAL '1 hour')""" if fill else ""
    rows = con.execute(scope(con, with_followups, historical=historical) + f""",
        classified AS (SELECT *, ({due}) AS ready, {priority} AS priority FROM scope),
        due_orders AS (
            SELECT *, followup AND coalesce(last_status,'')='Delivered' AS delivered_followup,
                   count(DISTINCT nullif(lower(trim(C端承运商)),'')) OVER (PARTITION BY number)>1 AS conflict
            FROM classified WHERE ready {extra}
            QUALIFY row_number() OVER (PARTITION BY number ORDER BY shipped_at DESC, order_no)=1
        ), ranked AS (
            SELECT *, row_number() OVER (PARTITION BY ready, delivered_followup
                ORDER BY CASE WHEN ready THEN priority END, (ready AND followup) DESC, checked_at NULLS FIRST, shipped_at DESC, number) AS lane_rank
            FROM due_orders
        )
        SELECT number, 物流商, C端承运商, carrier, last_event, last_status, conflict,
               count(*) FILTER (WHERE ready) OVER() AS waiting,ready FROM ranked
        ORDER BY ready DESC, lane_rank / (CASE WHEN delivered_followup THEN 1.0 ELSE 3.0 END),
                 delivered_followup, number LIMIT ?
    """, [*args, limit]).fetchall()
    if stats is not None:
        waiting = rows[0][-2] if rows else 0
        stats.update(remaining=max(0, waiting-limit), filled=max(0, len(rows)-waiting))
    return [r[:-2] for r in rows]


def save_checks(con, rows):
    con.execute(f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
            number VARCHAR PRIMARY KEY, carrier INTEGER, checked_at TIMESTAMP NOT NULL,
            verified_at TIMESTAMP, outcome VARCHAR NOT NULL, error_code INTEGER
        )
    """)
    con.execute(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS registered_codes VARCHAR")
    if not rows:
        return
    con.execute(f"""
        INSERT INTO {TABLE} (number,carrier,checked_at,verified_at,outcome,error_code,registered_codes)
        SELECT unnest(?),unnest(?),unnest(?),unnest(?),unnest(?),unnest(?),unnest(?)
        ON CONFLICT (number) DO UPDATE SET carrier=excluded.carrier, checked_at=excluded.checked_at,
            verified_at=CASE WHEN excluded.carrier IS DISTINCT FROM {TABLE}.carrier THEN excluded.verified_at
                             ELSE coalesce(excluded.verified_at,{TABLE}.verified_at) END,
            outcome=excluded.outcome, error_code=excluded.error_code,
            registered_codes=coalesce(excluded.registered_codes,{TABLE}.registered_codes)
    """, list(zip(*rows)))


def order_check(con, number):
    if not number or not core.columns(con, TABLE):
        return None
    registration = "registered_codes" if "registered_codes" in core.columns(con, TABLE) else "NULL::VARCHAR"
    result = con.execute(f"""
        SELECT checked_at AS lastAttempt, verified_at AS lastVerified, outcome, error_code AS errorCode,
               carrier AS carrierCode, {registration} AS registeredCodes
        FROM {TABLE} WHERE number=?
    """, [number])
    row = result.fetchone()
    return dict(zip((column[0] for column in result.description), row)) if row else None


def coverage(con=None):
    if con is None:
        with closing(core.duck()) as reader:
            return coverage(reader)
    result = con.execute(scope(con) + """
        SELECT count(*) AS orders, count(DISTINCT number) AS waybills,
               count(*) FILTER (WHERE older) AS olderOrders,
               count(*) FILTER (WHERE shipped_at>=now-INTERVAL '14 days' AND checked_at IS NULL) AS recentUnchecked,
               round(quantile_cont(date_diff('minute',checked_at,now)/60.0,.95)
                     FILTER (WHERE shipped_at>=now-INTERVAL '14 days'),1) AS recentCheckP95Hours,
               count(*) FILTER (WHERE checked_at IS NULL) AS uncheckedOrders,
               count(*) FILTER (WHERE checked_at IS NULL OR checked_at<now-INTERVAL '24 hours') AS overdueAttempts,
               count(*) FILTER (WHERE verified_at>=now-INTERVAL '24 hours') AS verified24h,
               count(*) FILTER (WHERE older AND checked_at IS NULL) AS olderUnchecked,
               count(*) FILTER (WHERE older AND verified_at>=now-INTERVAL '24 hours') AS olderVerified24h,
               count(*) FILTER (WHERE outcome IS NOT NULL AND outcome<>'verified') AS exceptionOrders
        FROM scope
    """)
    return dict(zip((column[0] for column in result.description), result.fetchone()))


def carrier_conflicts(con):
    if not core.columns(con, TABLE):
        return []
    codes = "v.registered_codes" if "registered_codes" in core.columns(con, TABLE) else "NULL::VARCHAR"
    rows = con.execute(f"""
        SELECT o.物流商 AS provider, o.C端承运商 AS channel, v.carrier AS expectedCarrier,
               {codes} AS registeredCodes, count(*) AS orders, count(DISTINCT v.number) AS waybills
        FROM fct_order o JOIN {TABLE} v ON o.单号归一=v.number
        WHERE {core.active_order()} AND v.outcome='carrier_conflict'
        GROUP BY 1,2,3,4 ORDER BY orders DESC,provider,channel
    """)
    fields = [column[0] for column in rows.description]
    result = [dict(zip(fields,row)) for row in rows.fetchall()]
    from track17 import carrier_lookup
    for row in result:
        if row["expectedCarrier"] is None:
            row["expectedCarrier"], _ = carrier_lookup(row["provider"], row["channel"], None, False)
    return result
