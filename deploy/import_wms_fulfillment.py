"""Insert bounded WMS orders into the hub's existing fulfillment tables."""
from contextlib import closing
import argparse
import hashlib
import json
from pathlib import Path

import duckdb

from app import core
from app.carrier_delivery import DELIVERED_BJ, DELIVERY_CLOCK, reporting_facts
from app.order_time import wms_clock_basis
from app.ops_gateway import GatewayError
from app.waybill import key_sql, shipped_waybill_sql
from app.wms_fulfillment import MAX_ITEMS, MAX_ORDERS, local_time, project
from build_orders import DDL
from deploy.apply_hub_fulfillment import _apply_tables, _columns, _fields, _one


ITEM_COLUMNS = (
    "履约单号", "出库单号", "订单号", "平台订单号", "平台", "仓库代码", "出库单状态",
    "物流服务商", "当前渠道", "快递单号", "转单号", "头程运单号", "目的国家英文名称",
    "创建时间_ts", "支付时间_ts", "签出时间_ts", "签收时间_ts", "打包时间_ts",
    "创建日期", "创建月份", "sku", "商品名称", "产品类目（二级类目）", "批次码", "数量",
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
        if not created or shipped and shipped < created or signed and signed < (shipped or created):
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
    con.execute("""
        CREATE TEMP TABLE in_items AS SELECT i.* FROM wms_items i
        ANTI JOIN fct_order USING (履约单号)
        ANTI JOIN 履约单明细 USING (履约单号)
    """)
    return _one(con, "SELECT count(DISTINCT 履约单号) FROM in_items")


def stage_orders(con):
    # The API supplies epoch milliseconds. The raw WMS clock above is already in Beijing time.
    con.execute("""
        CREATE TEMP TABLE in_clock AS SELECT 履约单号, max(签收时间_ts) AS signed_local,
             'Asia/Shanghai' AS zone, max(签收时间_ts) AS signed_beijing
        FROM in_items GROUP BY 1 HAVING max(签收时间_ts) IS NOT NULL
    """)
    con.execute("""
        CREATE TEMP TABLE wms_raw AS SELECT i.*, NULL::VARCHAR AS 目的国家中文名称,
             NULL::VARCHAR AS "C端显示物流服务商名称" FROM in_items i
    """)
    waybill = shipped_waybill_sql()
    ddl = DDL.format(waybill=waybill, waybill_key=key_sql(waybill), current_channel="max(当前渠道)",
                     clock_basis="CASE WHEN b.签收时区='Asia/Shanghai' THEN '北京时间' END",
                     export_cutoff="NULL::TIMESTAMP")
    ddl = (ddl.replace("CREATE OR REPLACE TABLE fct_order", "CREATE TEMP TABLE wms_orders")
           .replace("FROM 履约单明细", "FROM wms_raw").replace("LEFT JOIN fct_delivery_clock", "LEFT JOIN in_clock"))
    con.execute(ddl)
    reported = reporting_facts(con, "wms_orders", page_only=True)
    con.execute(f"""
        CREATE TEMP TABLE in_orders AS SELECT
             o.*, true AS has_items, a.物流分钟 AS measured_minutes, a.{DELIVERY_CLOCK} AS source_clock,
             a."17TRACK妥投UTC", a.妥投统计来源, {wms_clock_basis("o")} AS WMS时间口径,
             a.{DELIVERED_BJ} AS 统计妥投北京时间, NULL::TIMESTAMP AS analytics_pickup,
             NULL::TIMESTAMP AS analytics_online, '' AS analytics_state, '未识别' AS analytics_region
        FROM wms_orders o JOIN {reported} a USING (履约单号)
    """)
    for name, table in (("status", "trk_status"), ("events", "trk_event"), ("ledger", "sync_ledger")):
        con.execute(f"CREATE TEMP TABLE in_{name} AS SELECT * FROM {table} LIMIT 0")


def apply(records, *, actor, commit):
    if not core.managed_hub_site() or not core.DUCK_DB.is_file() or not core.OPS_DB.is_file():
        raise GatewayError("WMS_WRONG_SITE", "站点履约库或操作库不可用。", 503)
    rows, total = item_rows(records)
    if not rows:
        return {"read": 0, "new": 0, "verified": 0, "committed": False}
    try:
        with closing(duckdb.connect(str(core.DUCK_DB), read_only=not commit)) as db:
            db.begin()
            try:
                new = stage_items(db, rows)
                result = {"read": total, "new": new, "verified": 0, "committed": False}
                if new:
                    stage_orders(db)
                if new and commit:
                    actual = _apply_tables(db, {"orders": [new]})
                    if actual["new_orders"] != new or actual["updated_orders"]:
                        raise ValueError("Unexpected WMS insert counts")
                    verified = _one(db, """SELECT count(*) FROM wms_orders w JOIN fct_order f USING (履约单号)
                                        WHERE w.件数=f.件数 AND w.明细行数=f.明细行数""")
                    if verified != new:
                        raise ValueError("WMS fulfillment read-back did not match")
                    result.update(verified=verified, committed=True)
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
