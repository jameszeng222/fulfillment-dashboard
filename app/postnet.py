"""Business delivery at a South African PostNet collection point.

Keep WMS and the provider feed immutable. Materialize only scoped evidence,
keyed by fulfillment and normalized waybill to prevent cross-order leakage.
"""
from . import core, tracking_archive

TABLE = "hub_postnet_delivery"
SUB = "PostNet_StationDelivered"
RECEIPT = "PostNet_ReceiptDelivered"
SUBS = (SUB, RECEIPT)
ELIGIBLE = "('AvailableForPickup','InTransit','OutForDelivery','DeliveryFailure','Expired','InfoReceived','NotFound')"
SIGNED = r"(?i)^delivered(\s*\(.+\))?$"
NEGATIVE = r"(?i)\b(return(ed)?|reject(ed)?|refused?|cancelled|failed|unsuccessful|sender|not delivered)\b"
PHRASE = r"(?i)\bshipment\s+delivered\s+to\s+postnet\b"


def channel(alias):
    return f"""(lower(trim({alias}.物流商)) IN ('postnet','posnet')
        OR lower(trim({alias}.当前渠道)) IN ('postnet','posnet','思创postnet','思创posnet'))"""


def explicit(alias):
    return f"""(regexp_matches(trim({alias}.最新描述),'{SIGNED}')
              AND NOT regexp_matches({alias}.最新描述,'{NEGATIVE}'))"""


def join(db, alias="o"):
    if not core.columns(db,TABLE):
        return "", "FALSE"
    return (f"LEFT JOIN {TABLE} station ON station.履约单号={alias}.履约单号 "
            f"AND station.number={alias}.单号归一", "station.履约单号 IS NOT NULL")


def refresh(db, source):
    if source not in ("carrier_scope","track_scope","fct_order"):
        raise ValueError("Invalid PostNet scope")
    if not {"物流商","当前渠道","创建时间","支付时间","单号归一","状态"} <= core.columns(db,source):
        return
    if not {"最新描述","最新事件时间","状态","carrier"} <= core.columns(db,"trk_status"):
        return
    db.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}(
        履约单号 VARCHAR PRIMARY KEY,number VARCHAR NOT NULL,instant TIMESTAMP NOT NULL,
        wall VARCHAR,evidence VARCHAR NOT NULL)""")
    if source == "fct_order":
        db.execute(f"DELETE FROM {TABLE}")
    else:
        db.execute(f"DELETE FROM {TABLE} WHERE 履约单号 IN (SELECT 履约单号 FROM {source})")
    if not db.execute(f"SELECT 1 FROM {source} o WHERE {channel('o')} LIMIT 1").fetchone():
        return
    db.execute(f"""CREATE OR REPLACE TEMP TABLE station_orders AS
        SELECT o.履约单号,o.单号归一 AS number,greatest(o.创建时间,o.支付时间) AS earliest
        FROM {source} o WHERE {channel('o')} AND o.状态 IS DISTINCT FROM '已取消'
          AND nullif(o.单号归一,'') IS NOT NULL""")
    tracking,_,_ = tracking_archive.sources(db,"SELECT number FROM station_orders")
    db.execute(f"""CREATE OR REPLACE TEMP TABLE station_pending AS
        SELECT o.*,s.状态,s.最新描述,s.最新事件时间,s.最新事件当地时间
        FROM station_orders o JOIN {tracking} s ON s.单号=o.number
        WHERE s.carrier=100644 AND s.状态 IN {ELIGIBLE}
          AND (s.状态='AvailableForPickup' OR {explicit('s')})""")
    if not db.execute("SELECT 1 FROM station_pending LIMIT 1").fetchone():
        return
    sources = ["""SELECT number,最新事件时间 AS instant,最新事件当地时间 AS wall,
                         最新描述 AS description,'summary' AS evidence FROM station_pending"""]
    fields = core.columns(db,"trk_event")
    if {"描述","事件时间","运输商代码"} <= fields:
        wall = "当地时间" if "当地时间" in fields else "NULL::VARCHAR"
        sources.append(f"""SELECT 单号,事件时间,{wall},描述,'event' FROM trk_event
            WHERE 单号 IN (SELECT number FROM station_pending) AND (运输商代码=100644 OR 运输商代码 IS NULL)""")
    archive = tracking_archive.EVENT_TABLE
    if {"tracking_no","event_time_utc","description","carrier_code"} <= core.columns(db,archive):
        wall = "event_time_iso" if "event_time_iso" in core.columns(db,archive) else "NULL::VARCHAR"
        sources.append(f"""SELECT tracking_no,timezone('UTC',try_cast(event_time_utc AS TIMESTAMPTZ)),
            {wall},description,'archive' FROM {archive}
            WHERE carrier_code=100644 AND tracking_no IN (SELECT number FROM station_pending)""")
    db.execute(f"""INSERT INTO {TABLE}
        WITH evidence AS ({" UNION ALL ".join(sources)})
        SELECT p.履约单号,p.number,e.instant,e.wall,
               IF(p.状态='AvailableForPickup',e.evidence,'receipt_'||e.evidence)
        FROM station_pending p JOIN evidence e USING(number)
        WHERE ((p.状态='AvailableForPickup' AND (
                    regexp_matches(e.description,?) OR e.evidence='summary'
                    OR regexp_matches(e.description,'(?i)^ready for collection *[(]received at postnet\\b')))
            OR (p.状态<>'AvailableForPickup' AND e.instant=p.最新事件时间
                AND trim(e.description)=trim(p.最新描述)
                AND NOT EXISTS (SELECT 1 FROM evidence later WHERE later.number=p.number
                               AND later.instant>p.最新事件时间)))
          AND (p.最新事件时间 IS NULL OR e.instant<=p.最新事件时间)
          AND e.instant<=timezone('UTC',current_timestamp)
          AND (p.earliest IS NULL OR e.instant+INTERVAL '8 hours'>=p.earliest)
        QUALIFY row_number() OVER(PARTITION BY p.履约单号
            ORDER BY e.instant,e.evidence='summary',e.wall IS NULL,e.evidence)=1""",[PHRASE])


def marked(db,ops,tables):
    """Exclude spurious post-delivery alerts from the KPI. Retain the audit log."""
    matched = db.execute(f"SELECT 履约单号,instant,starts_with(evidence,'receipt_') FROM {TABLE}").fetchall() if core.columns(db,TABLE) else []
    if matched:
        ops.execute("CREATE TEMP TABLE IF NOT EXISTS station_receipts(no TEXT PRIMARY KEY, instant TEXT, receipt INTEGER)")
        ops.execute("DELETE FROM station_receipts")
        ops.executemany("INSERT INTO station_receipts VALUES(?,?,?)",[(n,t.isoformat(),int(receipt)) for n,t,receipt in matched])
    queries = []
    for table in ("alerts","alert_history"):
        if table not in tables:
            continue
        sql = f"SELECT order_no FROM {table} a WHERE a.order_no IS NOT NULL"
        if matched:
            sql += """ AND NOT EXISTS (SELECT 1 FROM station_receipts p WHERE p.no=a.order_no
                AND ((a.track_status='AvailableForPickup' AND a.rule='delivery_failure')
                  OR ((p.receipt OR a.track_status='AvailableForPickup')
                      AND a.rule IN ('delivery_failure','transport_timeout','no_update','stagnation','not_online')
                      AND julianday(coalesce(a.first_seen_at,a.synced_at))>=julianday(p.instant))))"""
        queries.append(sql)
    return [r[0] for r in ops.execute(" UNION ".join(queries))] if queries else []
