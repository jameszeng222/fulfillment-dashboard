"""Merge bounded WMS orders into the hub's existing fulfillment tables."""
from contextlib import closing
import argparse
import hashlib
import json
from pathlib import Path

import duckdb

from app import core
from app.hub_writer import facts_writer, queue_alerts, refresh_scans
from app.carrier_delivery import DELIVERED_BJ, DELIVERY_CLOCK, reporting_facts
from app.order_time import wms_clock_basis
from app.ops_gateway import GatewayError
from app.waybill import key_sql, shipped_waybill_sql
from app.wms_fulfillment import MAX_ITEMS, MAX_ORDERS, local_time, project, postal_zones, recipient_name
from build_orders import DDL
from deploy.apply_hub_fulfillment import _apply_tables, _columns, _fields, _one


ITEM_COLUMNS = (
    "履约单号", "出库单号", "订单号", "平台订单号", "平台", "仓库代码", "出库单状态",
    "物流服务商", "当前渠道", "快递单号", "转单号", "头程运单号", "目的国家英文名称",
    "创建时间_ts", "支付时间_ts", "签出时间_ts", "签收时间_ts", "打包时间_ts",
    "创建日期", "创建月份", "C端显示物流服务商名称", "省、州", "城市", "邮编", "签出重/g",
    "履约单创建人", "履约单创建原因", "sku", "商品名称", "产品类目（二级类目）", "批次码", "数量",
)


def field(value, *, required=False):
    if value is None or isinstance(value, (str, int)):
        result = str(value).strip() if value is not None else ""
        if len(result) <= 400 and (result or not required):
            return result or None
    raise ValueError("Invalid WMS field")


def item_rows(records):
    if not isinstance(records, list) or len(records) > MAX_ORDERS:
        raise ValueError("WMS order limit exceeded")
    used = set()
    rows = []
    for payload in records:
        order = project(payload)
        number = field(order["performOrderNo"], required=True)
        if number in used:
            raise ValueError("Duplicate WMS fulfillment number")
        used.add(number)
        created = local_time(order["createTime"])
        shipped = local_time(order["signOffTime"])
        signed = local_time(order["signTime"])
        # Preserve anomalous raw signatures. build_orders validates the clock and
        # excludes these from delivery KPIs without blocking the entire window.
        if not created or shipped and shipped < created:
            raise ValueError("Invalid WMS chronology")
        items = order["performDetails"]
        state = ("已取消" if order["performOrderState"] == "CANCELED"
                 else field(order["performOrderStateRemark"], required=True))
        active = [item for item in items if item["isCanceled"] not in ("TRUE", True, "YES", "1")]
        if not active and state == "已取消":
            active = items
        if not active or len(rows) + len(active) > MAX_ITEMS:
            raise ValueError("Missing SKU details or WMS item limit exceeded")
        order_values = (
            number, field(order["deliveryOrderNo"]), field(order["orderNo"]),
            field(order["platOrderNo"]), field(order["platCode"], required=True),
            field(order["warehouseCode"], required=True), state, field(order["logisticsSupplierName"]),
            field(order["logisticsChannelName"]), field(order["expressOrderNo"]),
            field(order["zhuanDanHao"]), field(order["boxExpressOrderNo"]),
            field(order["country"] or order["countryCode"]), created, local_time(order["payTime"]),
            shipped, signed, local_time(order["packFinishTime"]), created.date(), created.strftime("%Y-%m"),
            order["actuallySupplierName"], order["province"], order["city"], order["postalCode"],
            order["signOffWeight"], order["createUsername"], order["performReason"],
        )
        for item in active:
            amount = int(item["amount"])
            if amount <= 0 or amount != float(item["amount"]):
                raise ValueError("Invalid WMS SKU quantity")
            rows.append((*order_values, field(item["skuCode"], required=True), field(item["skuProductName"]),
                         field(item["categoryNameCn"]), field(item["batchCode"]), amount))
    return rows, len(used)


def stage_items(con, rows):
    names = _fields(ITEM_COLUMNS)
    con.execute(f"CREATE TEMP TABLE wms_items AS SELECT {names} FROM 履约单明细 LIMIT 0")
    con.executemany(f"INSERT INTO wms_items VALUES ({','.join('?' for _ in ITEM_COLUMNS)})", rows)
    # List responses omit some ERP fields. Never erase a verified value on replay.
    carry = ("支付时间_ts","打包时间_ts","C端显示物流服务商名称","省、州","城市","邮编",
             "签出重/g","履约单创建人","履约单创建原因","转单号")
    existing = ", ".join(f'any_value("{k}") AS "{k}"' for k in carry)
    shipment = {"C端显示物流服务商名称", "签出重/g", "转单号"}
    def fallback(k):
        field = f'o."{k}"'
        if k in shipment:
            return f'CASE WHEN i.快递单号 IS NOT DISTINCT FROM o.waybill THEN {field} END'
        return field
    updates = ", ".join(f'"{k}"=coalesce(i."{k}",{fallback(k)})' for k in carry)
    con.execute(f"""UPDATE wms_items i SET {updates} FROM (
        SELECT 履约单号, any_value(快递单号) AS waybill, {existing} FROM 履约单明细 SEMI JOIN wms_items USING(履约单号)
        GROUP BY 履约单号) o WHERE i.履约单号=o.履约单号""")
    # Compare raw WMS wall clocks with raw clocks, not with a converted
    # Beijing timestamp. A completion-only replay may omit the signature.
    con.execute("""UPDATE wms_items i SET 签收时间_ts=o.签收时间
        FROM fct_order o WHERE i.履约单号=o.履约单号 AND i.出库单状态='已完成'
          AND i.快递单号 IS NOT DISTINCT FROM o.快递单号 AND o.签收北京时间 IS NOT NULL
          AND (i.签收时间_ts IS NULL OR i.签收时间_ts<o.签收时间)""")
    # Refuse ambiguous mappings. Keep terminal states and later timestamps on replay.
    if _one(con, """SELECT count(*) FROM wms_items i JOIN fct_order o USING (履约单号)
                   WHERE o.平台 IS DISTINCT FROM i.平台 OR
                   (o.订单号 IS NOT NULL AND i.订单号 IS NOT NULL AND o.订单号<>i.订单号)"""):
        raise ValueError("WMS identity conflict")
    con.execute("""
        CREATE TEMP TABLE eligible AS
        SELECT DISTINCT i.履约单号 FROM wms_items i LEFT JOIN fct_order o USING (履约单号)
        WHERE o.履约单号 IS NULL OR (
          (o.状态 IS DISTINCT FROM '已取消' OR i.出库单状态='已取消')
          AND (o.状态 IS DISTINCT FROM '已完成' OR i.出库单状态 IN ('已完成','已取消'))
          AND (o.签收北京时间 IS NULL OR i.签收时间_ts>=o.签收时间)
          AND (o.签出时间 IS NULL OR i.签出时间_ts>=o.签出时间 OR i.出库单状态='已取消'))
    """)
    if _one(con, """SELECT count(*) FROM eligible e SEMI JOIN 履约单明细 USING (履约单号)
                   ANTI JOIN fct_order USING (履约单号)"""):
        raise ValueError("WMS orphan items")
    con.execute(f"""
        CREATE TEMP TABLE in_items AS
        WITH incoming AS (SELECT * FROM wms_items SEMI JOIN eligible USING (履约单号)),
             existing AS (SELECT {names} FROM 履约单明细 SEMI JOIN eligible USING (履约单号)),
             changed AS ((SELECT * FROM incoming EXCEPT ALL SELECT * FROM existing)
                         UNION ALL (SELECT * FROM existing EXCEPT ALL SELECT * FROM incoming))
        SELECT * FROM incoming SEMI JOIN changed USING (履约单号)
    """)
    return con.execute("""SELECT count(*) FILTER (WHERE o.履约单号 IS NULL), count(o.履约单号)
        FROM (SELECT DISTINCT 履约单号 FROM in_items) i LEFT JOIN fct_order o USING (履约单号)""").fetchone()


def stage_orders(con, records):
    # Some overseas warehouse signatures encode a destination wall clock in the
    # epoch field. Reuse the site's warehouse/carrier policy before validating.
    con.execute("CREATE TEMP TABLE zones(履约单号 VARCHAR, zone VARCHAR)")
    allowed = set(postal_zones().values())
    zones = [(r["performOrderNo"], r["destinationZone"]) for r in records if r.get("destinationZone") in allowed]
    if zones:
        con.executemany("INSERT INTO zones VALUES (?,?)", zones)
    con.execute("""
        CREATE TEMP TABLE wms_raw AS
        SELECT i.* REPLACE(coalesce(i."C端显示物流服务商名称",
               CASE WHEN i.快递单号 IS NOT DISTINCT FROM o.快递单号 THEN o.C端承运商 END) AS "C端显示物流服务商名称"),
               coalesce(o.目的国中文,c.cn) AS 目的国家中文名称
        FROM in_items i LEFT JOIN fct_order o USING (履约单号)
        LEFT JOIN (SELECT 目的国, min(目的国中文) AS cn FROM fct_order
                   WHERE 目的国中文 IS NOT NULL GROUP BY 1 HAVING count(DISTINCT 目的国中文)=1) c
               ON c.目的国=i.目的国家英文名称
    """)
    con.execute(f"""
        CREATE TEMP TABLE in_clock AS WITH base AS (
            SELECT DISTINCT 履约单号, 仓库代码 AS 仓库, "C端显示物流服务商名称" AS C端承运商,
                   签收时间_ts AS signed_local FROM wms_raw WHERE 签收时间_ts IS NOT NULL
        ), clocks AS (
            SELECT b.履约单号, b.signed_local,
                   CASE WHEN {wms_clock_basis("b")}='目的地当地时间'
                        THEN coalesce(z.zone,nullif(c.zone,'Asia/Shanghai')) ELSE 'Asia/Shanghai' END AS zone
            FROM base b LEFT JOIN zones z USING (履约单号) LEFT JOIN fct_delivery_clock c USING (履约单号)
        ), instants AS (
            SELECT *, timezone(zone,signed_local) AS instant FROM clocks
        )
        SELECT 履约单号,signed_local,zone,CASE WHEN timezone(zone,instant)=signed_local
            AND timezone(zone,instant-INTERVAL '1 hour')<>signed_local
            AND timezone(zone,instant+INTERVAL '1 hour')<>signed_local
            THEN timezone('Asia/Shanghai',instant) END AS signed_beijing FROM instants
    """)
    waybill = shipped_waybill_sql()
    ddl = DDL.format(waybill=waybill, waybill_key=key_sql(waybill), current_channel="max(当前渠道)",
                     clock_basis="""CASE WHEN b.签出时间 IS NULL OR b.状态='已取消' THEN NULL
                                      WHEN b.签收时区='Asia/Shanghai' THEN '北京时间'
                                      ELSE '目的地当地时间' END""",
                     export_cutoff="NULL::TIMESTAMP")
    ddl = (ddl.replace("CREATE OR REPLACE TABLE fct_order", "CREATE TEMP TABLE wms_orders")
           .replace("FROM 履约单明细", "FROM wms_raw").replace("LEFT JOIN fct_delivery_clock", "LEFT JOIN in_clock"))
    con.execute(ddl)
    con.execute("""
        UPDATE wms_orders w SET 目的国中文=coalesce(w.目的国中文,o.目的国中文), C端承运商=coalesce(w.C端承运商,
            CASE WHEN w.快递单号 IS NOT DISTINCT FROM o.快递单号 THEN o.C端承运商 END),
            支付时间=coalesce(w.支付时间,o.支付时间), 订单号=coalesce(w.订单号,o.订单号),
            平台订单号=coalesce(w.平台订单号,o.平台订单号)
        FROM fct_order o WHERE w.履约单号=o.履约单号
    """)
    reported = reporting_facts(con, "wms_orders", page_only=True)
    con.execute(f"""
        CREATE TEMP TABLE in_orders AS SELECT
             o.*, true AS has_items, a.物流分钟 AS measured_minutes, a.{DELIVERY_CLOCK} AS source_clock,
             a."17TRACK妥投UTC", a.妥投统计来源, {wms_clock_basis("o")} AS WMS时间口径,
             a.{DELIVERED_BJ} AS 统计妥投北京时间, NULL::TIMESTAMP AS analytics_pickup,
             NULL::TIMESTAMP AS analytics_online, '' AS analytics_state, '未识别' AS analytics_region
        FROM wms_orders o JOIN {reported} a USING (履约单号)
    """)
    con.execute("""
        UPDATE in_orders s SET analytics_state=a.analytics_state, analytics_region=a.analytics_region,
             analytics_pickup=CASE WHEN s.单号归一=a.单号归一 THEN a.analytics_pickup END,
             analytics_online=CASE WHEN s.单号归一=a.单号归一 THEN a.analytics_online END
        FROM fct_analytics a WHERE a.履约单号=s.履约单号
    """)
    from app.us_analysis import _state_reference, _normalize, US_COUNTRIES
    states, aliases = _state_reference()
    resolved = []
    for num, state in con.execute(f"""SELECT DISTINCT 履约单号,"省、州" FROM in_items
            WHERE lower(trim(目的国家英文名称)) IN {US_COUNTRIES} AND "省、州" IS NOT NULL""").fetchall():
        code = aliases.get(_normalize(state))
        if code:
            resolved.append((num,code,states[code]["region"]))
    if resolved:
        con.execute("""UPDATE in_orders o SET analytics_state=s.code, analytics_region=s.region
            FROM (SELECT unnest(?::VARCHAR[]) AS num, unnest(?::VARCHAR[]) AS code,
                         unnest(?::VARCHAR[]) AS region) s WHERE o.履约单号=s.num""", list(zip(*resolved)))
    for name, table in (("status", "trk_status"), ("events", "trk_event"), ("ledger", "sync_ledger")):
        con.execute(f"CREATE TEMP TABLE in_{name} AS SELECT * FROM {table} LIMIT 0")


def save_cancellations(db, records):
    """Keep first confirmation separate from the source's optional cancellation clock."""
    rows = []
    for record in records:
        if record.get("performOrderState") != "CANCELED" and record.get("performOrderStateRemark") != "已取消":
            continue
        created = local_time(record["createTime"])
        try:
            stamp = local_time(record.get("cancelTime"))
        except (ValueError, TypeError, OverflowError, OSError):
            stamp = None
        rows.append((record["performOrderNo"], created, stamp if stamp and stamp >= created else None))
    if not rows:
        return 0
    db.execute("""CREATE TABLE IF NOT EXISTS hub_wms_cancellations(
        number VARCHAR PRIMARY KEY, created TIMESTAMP NOT NULL, confirmed TIMESTAMP NOT NULL, canceled TIMESTAMP)""")
    return db.execute("""INSERT OR REPLACE INTO hub_wms_cancellations
        WITH batch AS (SELECT unnest(?::VARCHAR[]) AS number, unnest(?::TIMESTAMP[]) AS created,
                       unnest(?::TIMESTAMP[]) AS stamp),
        clock AS (SELECT timezone('Asia/Shanghai',current_timestamp) AS observed)
        SELECT b.number,b.created,coalesce(h.confirmed,observed),coalesce(h.canceled,CASE WHEN b.stamp<=observed THEN b.stamp END)
        FROM batch b JOIN fct_order o ON b.number=o.履约单号 AND b.created=o.创建时间
        LEFT JOIN hub_wms_cancellations h ON h.number=b.number AND h.created=b.created
        CROSS JOIN clock WHERE o.状态='已取消' AND
            (h.number IS NULL OR (h.canceled IS NULL AND b.stamp<=observed))
    """, list(zip(*rows))).fetchone()[0]


def save_recipients(db, records, *, fill_only=False):
    """Keep one local name per matched fulfillment, separate from report and SKU tables."""
    rows = [(field(r["performOrderNo"], required=True), field(r["platCode"], required=True),
             field(r["warehouseCode"], required=True), local_time(r["createTime"]),
             field(r.get("orderNo")), name)
            for r in records if (name := recipient_name(r))]
    if not rows:
        return 0
    db.execute("""CREATE TABLE IF NOT EXISTS hub_wms_recipients (
        number VARCHAR PRIMARY KEY, platform VARCHAR NOT NULL, warehouse VARCHAR NOT NULL,
        created TIMESTAMP NOT NULL, order_id VARCHAR, recipient VARCHAR NOT NULL)""")
    condition = "prior.number IS NULL" if fill_only else """(
        prior.number IS NULL OR prior.recipient IS DISTINCT FROM s.recipient
        OR prior.platform<>s.platform OR prior.warehouse<>s.warehouse
        OR prior.created<>s.created OR prior.order_id IS DISTINCT FROM o.订单号)"""
    return db.execute(f"""
        INSERT OR REPLACE INTO hub_wms_recipients
        WITH incoming AS (
            SELECT unnest(?::VARCHAR[]) AS number, unnest(?::VARCHAR[]) AS platform,
                   unnest(?::VARCHAR[]) AS warehouse, unnest(?::TIMESTAMP[]) AS created,
                   unnest(?::VARCHAR[]) AS order_id, unnest(?::VARCHAR[]) AS recipient
        )
        SELECT s.number,s.platform,s.warehouse,s.created,o.订单号,s.recipient
        FROM incoming s JOIN fct_order o ON o.履约单号=s.number AND o.平台=s.platform
            AND o.仓库=s.warehouse AND o.创建时间=s.created
            AND (s.order_id IS NULL OR s.order_id=o.订单号)
        LEFT JOIN hub_wms_recipients prior ON prior.number=s.number
        WHERE o.状态 IS DISTINCT FROM '已取消' AND {condition}
    """, list(zip(*rows))).fetchone()[0]


def apply(records, *, actor, commit):
    if not core.managed_hub_site() or not core.DUCK_DB.is_file() or not core.OPS_DB.is_file():
        raise GatewayError("WMS_WRONG_SITE", "站点履约库或操作库不可用。", 503)
    rows, total = item_rows(records)
    if not rows:
        return {"read": 0, "new": 0, "updated": 0, "verified": 0, "committed": False}
    try:
        with (facts_writer() if commit else closing(core.duck())) as db:
            db.begin()
            try:
                new, updated = stage_items(db, rows)
                changed = new + updated
                result = {"read": total, "new": new, "updated": updated, "verified": 0, "committed": False}
                if changed:
                    stage_orders(db, records)
                if changed and commit:
                    actual = _apply_tables(db, {"orders": [changed]})
                    if actual["new_orders"] != new or actual["updated_orders"] != updated:
                        raise ValueError("Unexpected WMS merge counts")
                    verified = _one(db, """SELECT count(*) FROM wms_orders w JOIN fct_order f USING (履约单号)
                                        WHERE w.件数=f.件数 AND w.明细行数=f.明细行数""")
                    if verified != changed:
                        raise ValueError("WMS fulfillment read-back did not match")
                    refresh_scans(db, "in_orders")
                    queue_alerts(db, "in_orders")
                    result.update(verified=verified, committed=True)
                # A name can arrive later without any SKU or status change.
                names = save_recipients(db, records) if commit else 0
                cancellations = save_cancellations(db, records) if commit else 0
                if commit and (changed or names or cancellations):
                    result.update(recipients=names, committed=True)
                    with core.ops() as ops:
                        ops.execute("BEGIN IMMEDIATE")
                        core.audit(actor, "wms_fulfillment_import", "", result, connection=ops)
                        db.commit()
                else:
                    db.rollback()
                return result
            except BaseException:
                try:
                    db.rollback()
                except duckdb.TransactionException:
                    pass
                raise
    except (duckdb.IOException, duckdb.ConnectionException) as error:
        if not any(key in str(error).lower() for key in ("lock", "different configuration")):
            raise
        raise GatewayError("WMS_DB_BUSY", "履约库暂时正忙，请稍后重试。", 409) from error


def main():
    from deploy.apply_hub_fulfillment import bind_runtime_paths

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.payload.stat().st_size > 4 * 1024 * 1024:
        raise SystemExit("WMS payload exceeds allowed size")
    raw = args.payload.read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.sha256:
        raise SystemExit("WMS payload checksum mismatch")
    bind_runtime_paths()
    try:
        result = apply(json.loads(raw), actor="site-maintenance", commit=args.apply)
    except GatewayError as error:
        raise SystemExit(error.code) from None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
