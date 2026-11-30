"""Shipment-item and category analysis using the fulfillment and SKU facts."""
from datetime import timedelta
from functools import lru_cache

from . import analytics_snapshot, core
from .carrier_delivery import warehouse_region


@lru_cache(maxsize=12)
def report(_snapshot, days, platforms, warehouses):
    with core.duck() as con:
        facts = core.active_facts(core.order_facts(con))
        end = con.execute(f"SELECT max(签出时间)::DATE FROM {facts}").fetchone()[0]
        if end is None or not core.columns(con, "v_order_sku"):
            return {"start": None, "end": None, "rows": [], "categories": [], "summary": None, "weekly": []}
        start = end - timedelta(days=days - 1)
        groups = analytics_snapshot.SPLIT_TABLE
        if not core.columns(con, groups):
            groups = f"""(SELECT coalesce(trim(平台),'') AS platform,trim(订单号) AS order_no,
                               CASE WHEN count(*)>1 THEN 'split' ELSE 'single' END AS kind
                        FROM {facts} WHERE nullif(trim(订单号),'') IS NOT NULL GROUP BY 1,2)"""
        con.execute(f"""
            CREATE TEMP TABLE sku_items AS
            SELECT o.履约单号 AS fulfillment, upper(trim(s.sku)) AS sku,
                   coalesce(trim(o.平台),'') AS platform, nullif(trim(o.订单号),'') AS order_no,
                   o.签出时间::DATE AS shipped_date, o.支付时间 IS NOT NULL AS paid,
                   {warehouse_region('o.仓库')} AS region, coalesce(g.kind<>'single',false) AS split,
                   nullif(trim(s.类目),'') AS category, nullif(trim(s.商品名称),'') AS name, s.数量 AS units
            FROM {facts} o JOIN v_order_sku s USING (履约单号)
            LEFT JOIN {groups} g ON g.platform=coalesce(trim(o.平台),'') AND g.order_no=trim(o.订单号)
            WHERE o.签出时间>=? AND o.签出时间<? AND nullif(trim(s.sku),'') IS NOT NULL AND s.数量>0
              AND (NOT ? OR o.平台 IN (SELECT unnest(?::VARCHAR[])))
              AND (NOT ? OR o.仓库 IN (SELECT unnest(?::VARCHAR[])))
        """, [start, end + timedelta(days=1), bool(platforms), list(platforms), bool(warehouses), list(warehouses)])
        con.execute("""
            CREATE TEMP TABLE sku_scoped AS
            WITH labels AS (
                SELECT sku, arg_max(name, shipped_date ORDER BY name) AS name,
                       coalesce(arg_max(category, shipped_date ORDER BY category), '未填写品类') AS category
                FROM sku_items GROUP BY sku
            )
            SELECT i.* EXCLUDE (name,category), l.name, l.category
            FROM sku_items i JOIN labels l USING (sku)
        """)
        cursor = con.execute("""
            SELECT grouping_id(category,sku) AS level, category, sku, max(name) AS name,
                   count(DISTINCT sku) AS skus, sum(units)::BIGINT AS shipped,
                   coalesce(sum(units) FILTER (WHERE paid),0)::BIGINT AS "paidShipped",
                   coalesce(sum(units) FILTER (WHERE region='domestic'),0)::BIGINT AS domestic,
                   coalesce(sum(units) FILTER (WHERE region='overseas'),0)::BIGINT AS overseas,
                   count(DISTINCT fulfillment) AS fulfillments,
                   count(DISTINCT (platform,order_no)) FILTER (WHERE order_no IS NOT NULL) AS orders,
                   count(DISTINCT (platform,order_no)) FILTER (WHERE order_no IS NOT NULL AND split) AS splits
            FROM sku_scoped GROUP BY GROUPING SETS ((category,sku),(category),())
            ORDER BY shipped DESC NULLS LAST, category, sku
        """)
        names = [col[0] for col in cursor.description]
        rows, categories, summary = [], [], None
        for values in cursor.fetchall():
            row = dict(zip(names, values, strict=True))
            row["shipped"] = row["shipped"] or 0
            row["domesticRate"] = round(row["domestic"] * 100 / row["shipped"], 1) if row["shipped"] else None
            row["splitRate"] = round(row["splits"] * 100 / row["orders"], 1) if row["orders"] else None
            group = row.pop("level")
            if group == 0:
                rows.append(row)
            elif group == 1:
                categories.append(row)
            else:
                summary = row
        weekly = con.execute("""
            SELECT time_bucket(INTERVAL '7 days', shipped_date)::DATE::VARCHAR AS week, category,
                   sum(units)::BIGINT AS shipped,
                   coalesce(sum(units) FILTER (WHERE region='domestic'),0)::BIGINT AS domestic,
                   coalesce(sum(units) FILTER (WHERE region='overseas'),0)::BIGINT AS overseas
            FROM sku_scoped GROUP BY GROUPING SETS ((week,category),(week)) ORDER BY week
        """).fetchall()
    return {"start": start.isoformat(), "end": end.isoformat(), "rows": rows, "categories": categories,
            "summary": summary, "weekly": [{"week": w, "category": c, "domestic": d, "overseas": o,
                                            "unknown": s-d-o} for w, c, s, d, o in weekly]}


def selection(data, category, mode, query, sort, ascending, page, size):
    skus = [row for row in data["rows"] if not category or row["category"] == category]
    categories = [row for row in data["categories"] if not category or row["category"] == category]
    source = skus if mode == "sku" else categories
    source = [row for row in source if query in " ".join(
        str(row.get(key) or "") for key in ("sku", "name", "category")).casefold()]
    source.sort(key=lambda row: (row[sort] is None, (row[sort] or 0) * (1 if ascending else -1)))
    total = len(source)
    page = min(page, max(1, (total+size-1)//size))
    metrics = ("domestic", "splitRate", "paidShipped")
    ranks = {}
    for metric in metrics:
        eligible = (row for row in (skus if mode == "sku" else categories)
                    if row[metric] is not None and (metric != "splitRate" or row["orders"] >= 100))
        ranks[metric] = sorted(eligible, key=lambda row: row[metric], reverse=True)[:5]
    return {"start": data["start"], "end": data["end"], "stockAvailable": False,
            "summary": (categories[0] if categories else None) if category else data["summary"],
            "categories": [row["category"] for row in data["categories"]],
            "weekly": [row for row in data["weekly"] if row["category"] == (category or None)],
            "ranks": ranks, "rows": source[(page-1)*size:page*size], "total": total, "page": page, "size": size}
