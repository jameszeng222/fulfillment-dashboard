"""Extract a strictly bounded incremental delta from the local source DuckDB for the managed hub.

Never exports full tables or full historical tracking event logs. Fails closed if any table reaches
the hard row cap (< 100,000 rows).
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import duckdb

from app.delivery_attainment import dispatch_days

HARD_ROW_CAP = 99_999

RAW_COLUMNS = (
    "平台", "出库单号", "订单号", "平台订单号", "履约单号", "仓库代码", "出库单状态",
    "sku", "商品名称", "产品类目（二级类目）", "批次码", "数量", "目的国家中文名称", "目的国家英文名称",
    "签收时间", "物流服务商", "C端显示物流服务商名称", "快递单号", "签出重/g", "省、州", "当前渠道",
    "预估计费重", "变更前物流预估价/人民币元", "创建时间_ts", "支付时间_ts", "分配时间_ts", "打包时间_ts",
    "签出时间_ts", "签收时间_ts", "时间异常", "创建日期", "创建月份", "快照批次",
)
ORDER_COLUMNS = (
    "履约单号", "出库单号", "快递单号", "单号归一", "平台", "仓库", "物流商", "C端承运商", "当前渠道",
    "目的国", "目的国中文", "状态", "订单号", "平台订单号", "创建时间", "支付时间", "签出时间",
    "签收时间", "签收北京时间", "签收时区", "签收校验截止", "创建日期", "创建月份", "件数",
    "sku数", "明细行数", "仓内分钟", "物流分钟", "已签收", "WMS签收异常",
)
ANALYTICS_EXTRA = (
    "WMS时间口径", "17TRACK妥投UTC", "统计妥投北京时间", "妥投统计来源",
    "analytics_pickup", "analytics_online", "analytics_state", "analytics_region",
)
STATUS_COLUMNS = (
    "单号", "carrier", "状态", "状态中文", "子状态", "最新事件时间", "最新描述", "地点",
    "是否签收", "签收时间", "运输天数", "下单后天数", "停滞天数", "EDD起", "EDD止", "风险因子",
    "查询时间", "最新事件当地时间", "签收当地时间",
)
EVENT_COLUMNS = (
    "单号", "事件时间", "主状态", "子状态", "描述", "地点", "是否签收", "入库时间",
    "运输商代码", "事件承运商代码", "事件承运商", "事件键", "原始顺序", "当地时间",
)


def _cols(names: tuple[str, ...], alias: str) -> str:
    return ", ".join(f'{alias}."{col}"' for col in names)


def extract_delta(source_dir: Path, watermark: dict, out_dir: Path) -> dict:
    db_path = source_dir / "履约单.duckdb"
    if not db_path.is_file():
        raise FileNotFoundError(f"Missing source DuckDB: {db_path}")

    max_created = date.fromisoformat(str(watermark["max_created"]))
    max_shipped = date.fromisoformat(str(watermark["max_shipped"]))
    max_trk_checked = str(watermark["max_trk_checked"])
    pending_floor = (max_created - timedelta(days=5)).isoformat()

    out_dir.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(db_path), read_only=True) as con:
        src_created, src_shipped, src_total, src_shipped_cnt = con.execute(
            "SELECT max(创建日期)::VARCHAR, max(签出时间)::DATE::VARCHAR, count(*), count(签出时间) FROM fct_order"
        ).fetchone()
        src_trk = con.execute("SELECT max(查询时间)::VARCHAR FROM trk_status").fetchone()[0]

        if (
            src_created == watermark["max_created"]
            and src_shipped == watermark["max_shipped"]
            and src_trk == max_trk_checked
            and src_total == watermark.get("orders")
            and src_shipped_cnt == watermark.get("shipped")
        ):
            summary = {"unchanged": True, "watermark": watermark}
            (out_dir / "manifest.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            print("UNCHANGED: source fulfillment watermark matches remote")
            return summary

        recent = (
            "(o.创建日期 >= ?::DATE OR coalesce(o.签出时间 >= ?::DATE, false) "
            "OR (o.创建日期 >= ?::DATE AND o.签出时间 IS NULL))"
        )
        new_track = "t.查询时间 > ?::TIMESTAMP"

        con.execute(
            f"""
            CREATE TEMP TABLE order_scope AS
            SELECT o.履约单号, {recent} AS has_items
            FROM fct_order o
            LEFT JOIN fct_analytics a USING (履约单号)
            LEFT JOIN trk_status t ON t.单号 = o.单号归一
            WHERE {recent}
               OR {new_track}
               OR a.统计妥投北京时间 >= ?::DATE
               OR (o.状态 = '已取消' AND o.签收校验截止 >= ?::DATE)
            """,
            [
                max_created.isoformat(), max_shipped.isoformat(), pending_floor,
                max_created.isoformat(), max_shipped.isoformat(), pending_floor,
                max_trk_checked, max_shipped.isoformat(), max_shipped.isoformat(),
            ],
        )
        order_count, distinct_orders = con.execute(
            "SELECT count(*), count(DISTINCT 履约单号) FROM order_scope"
        ).fetchone()
        if order_count != distinct_orders:
            raise RuntimeError("Duplicate orders in delta scope")
        if order_count > HARD_ROW_CAP:
            raise ValueError(f"Delta order scope {order_count} exceeds hard cap {HARD_ROW_CAP}")

        con.execute(
            """
            CREATE TEMP TABLE way_scope AS
            SELECT DISTINCT o.单号归一 AS way
            FROM fct_order o SEMI JOIN order_scope s USING (履约单号)
            WHERE nullif(o.单号归一, '') IS NOT NULL
            """
        )
        con.execute(
            f"""
            CREATE TEMP TABLE key_events AS
            SELECT {_cols(EVENT_COLUMNS, 'e')}
            FROM trk_event e
            JOIN trk_status t ON t.单号 = e.单号 AND t.签收时间 = e.事件时间
            SEMI JOIN way_scope w ON w.way = e.单号
            WHERE (e.主状态 = 'Delivered' OR starts_with(e.子状态, 'Delivered_'))
              AND (e.运输商代码 = t.carrier OR e.运输商代码 IS NULL)
              AND {new_track}
            QUALIFY row_number() OVER (
                PARTITION BY e.单号
                ORDER BY (e.当地时间 IS NOT NULL) DESC,
                         (e.运输商代码 = t.carrier) DESC NULLS LAST,
                         e.入库时间 DESC NULLS LAST
            ) = 1
            """,
            [max_trk_checked],
        )

        queries = {
            "orders": (
                f"""SELECT {_cols(ORDER_COLUMNS, 'o')}, s.has_items, {_cols(ANALYTICS_EXTRA, 'a')},
                           a.物流分钟 AS measured_minutes, a.妥投时效终点 AS source_clock
                    FROM fct_order o
                    JOIN order_scope s USING (履约单号)
                    LEFT JOIN fct_analytics a USING (履约单号)""",
                [],
            ),
            "items": (
                f"""SELECT {_cols(RAW_COLUMNS, 'r')}
                    FROM 履约单明细 r
                    SEMI JOIN (SELECT 履约单号 FROM order_scope WHERE has_items) s USING (履约单号)""",
                [],
            ),
            "clock": (
                """SELECT d.履约单号, d.signed_local, d.zone, d.signed_beijing
                   FROM fct_delivery_clock d SEMI JOIN order_scope USING (履约单号)""",
                [],
            ),
            "status": (
                f"""SELECT {_cols(STATUS_COLUMNS, 't')}
                    FROM trk_status t SEMI JOIN way_scope ON t.单号 = way
                    WHERE {new_track}""",
                [max_trk_checked],
            ),
            "events": ("SELECT * FROM key_events", []),
            "ledger": (
                """SELECT sha256, 'ERP 批次 ' || CAST(ingested_at AS DATE)::VARCHAR AS filename,
                          size_bytes, rows, orders, 创建日起, 创建日止, batch, ingested_at
                   FROM sync_ledger WHERE ingested_at >= ?::DATE""",
                [max_created.isoformat()],
            ),
        }

        files_meta = {}
        for name, (sql, params) in queries.items():
            cnt = con.execute(f"SELECT count(*) FROM ({sql})", params).fetchone()[0]
            if cnt > HARD_ROW_CAP:
                raise ValueError(f"Delta table {name} ({cnt} rows) exceeds hard cap {HARD_ROW_CAP}")
            dest = out_dir / f"{name}.parquet"
            con.execute(f"COPY ({sql}) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [*params, str(dest)])
            files_meta[name] = [cnt, hashlib.sha256(dest.read_bytes()).hexdigest()]

        expected = {
            "facts": list(con.execute(
                "SELECT count(*), count(签出时间), max(创建日期)::VARCHAR, max(签出时间)::DATE::VARCHAR FROM fct_order"
            ).fetchone()),
            "overview": list(con.execute(
                f"""SELECT count(*), sum(件数), count(统计妥投北京时间),
                           count(*) FILTER (WHERE {dispatch_days()} BETWEEN 0 AND 6)
                    FROM fct_analytics o WHERE 签出时间 IS NOT NULL"""
            ).fetchone()),
            "split": list(con.execute(
                """WITH k AS (
                       SELECT DISTINCT coalesce(trim(平台), '') AS platform, trim(订单号) AS order_no
                       FROM fct_analytics WHERE 签出时间 IS NOT NULL AND nullif(trim(订单号), '') IS NOT NULL
                   )
                   SELECT count(*), count(*) FILTER (WHERE kind <> 'single'),
                          count(*) FILTER (WHERE kind = 'same'), count(*) FILTER (WHERE kind = 'cross')
                   FROM fct_analytics_order_groups SEMI JOIN k USING (platform, order_no)"""
            ).fetchone()),
        }

    manifest = {
        "unchanged": False,
        "watermark": watermark,
        "files": files_meta,
        "expected": expected,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Extracted fulfillment delta:", {k: v[0] for k, v in files_meta.items()}, "target cutoff:", expected["facts"][2:])
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--watermark", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    watermark = json.loads(args.watermark.read_text(encoding="utf-8"))
    extract_delta(args.source.resolve(), watermark, args.out.resolve())


if __name__ == "__main__":
    main()
