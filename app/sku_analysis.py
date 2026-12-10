"""Shipment-item and category analysis using the fulfillment and SKU facts."""
from datetime import datetime, time, timedelta
from functools import lru_cache
import gzip
import json

from . import analytics_snapshot, core, product_lines, report_snapshots
from .carrier_delivery import warehouse_region
from .filter_time import DATE_BASIS_FIELDS, REPORTING_WEEKS


ORDER_COUNTS = """
    count(DISTINCT (platform,order_no)) FILTER (WHERE order_no IS NOT NULL) AS orders,
    count(DISTINCT (platform,order_no)) FILTER (WHERE order_no IS NOT NULL AND split) AS splits
"""


def _prepared_report(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8") as cached:
            return json.load(cached)
    except (OSError, EOFError, ValueError):
        return None


def _exclude_mainland_packaging(con):
    fields = core.columns(con, "fct_order")
    country_fields = [f"nullif(lower(trim(o.{field})), '')"
                      for field in ("目的国", "目的国中文") if field in fields]
    if not country_fields:
        return ""
    destination = f"coalesce({', '.join(country_fields)}, '')"
    return f"""AND NOT (
        upper(trim(s.sku)) IN ('MU6044798189','MU4842041055')
        AND {destination} IN ('china','cn','chn','mainland china','中国','中国大陆','中国内地')
    )"""


@lru_cache(maxsize=12)
def report(_snapshot, days, *, date_basis="shipped", cond="", args=(), date_scope=None, product_line="", line_version=None):
    if _snapshot and not (days or date_basis != "shipped" or cond or date_scope or product_line):
        cached = _prepared_report(report_snapshots.path_for(_snapshot, report_snapshots.SKU))
        if cached is not None:
            return cached
    with core.duck() as con:
        return calculate(con, days, date_basis=date_basis, cond=cond, args=args, date_scope=date_scope,
                         product_line=product_line, line_version=line_version)


def _prepare_items(con, days, date_basis, cond, args, date_scope, product_line, line_version, *, include_line=False):
    facts = core.active_facts(core.order_facts(con))
    field = DATE_BASIS_FIELDS[date_basis]
    start, end = con.execute(f"""SELECT min({field})::DATE, max({field})::DATE
        FROM {facts} WHERE 签出时间 IS NOT NULL""").fetchone()
    if end is None or not core.columns(con, "v_order_sku"):
        return None
    if date_scope is not None:
        period, period_args = date_scope
        start, end = con.execute(f"""
            SELECT min(o.{field})::DATE,max(o.{field})::DATE FROM {facts} o
            WHERE o.签出时间 IS NOT NULL{period}
        """, list(period_args)).fetchone()
    elif days:
        start = end - timedelta(days=days - 1)
    preset = days and date_scope is None
    time_limit = f"AND o.{field}>=? AND o.{field}<?" if preset else ""
    bounds = [start, end + timedelta(days=1)] if preset else []
    groups = analytics_snapshot.SPLIT_TABLE
    if not core.columns(con, groups):
        groups = f"""(SELECT coalesce(trim(平台),'') AS platform,trim(订单号) AS order_no,
                           CASE WHEN count(*)>1 THEN 'split' ELSE 'single' END AS kind
                    FROM {facts} WHERE nullif(trim(订单号),'') IS NOT NULL GROUP BY 1,2)"""
    line_join, line_args = product_lines.join(line_version, product_line, include_line=include_line)
    line_expr = f"coalesce(p.product_line, '{product_lines.UNMATCHED}')"
    line_column = f', {line_expr} AS product_line' if include_line else ''
    filter_line = include_line and product_line
    line_condition = f" AND {line_expr}=?" if filter_line else ""
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE sku_items AS
        SELECT o.履约单号 AS fulfillment, upper(trim(s.sku)) AS sku,
               coalesce(trim(o.平台),'') AS platform, nullif(trim(o.订单号),'') AS order_no,
               o.{field}::DATE AS period_date, o.签出时间 AS shipped_at, o.支付时间 IS NOT NULL AS paid,
               {warehouse_region('o.仓库')} AS region, coalesce(g.kind<>'single',false) AS split,
               nullif(trim(s.类目),'') AS category, nullif(trim(s.商品名称),'') AS name, s.数量 AS units{line_column}
        FROM {facts} o JOIN v_order_sku s USING (履约单号)
        {line_join}
        LEFT JOIN {groups} g ON g.platform=coalesce(trim(o.平台),'') AND g.order_no=trim(o.订单号)
        WHERE o.签出时间 IS NOT NULL AND o.{field} IS NOT NULL AND nullif(trim(s.sku),'') IS NOT NULL AND s.数量>0
          {_exclude_mainland_packaging(con)} {time_limit}{cond}{line_condition}
    """, [*line_args, *bounds, *args, *([product_line] if filter_line else [])])
    return start, end


def _prepare_labels(con):
    con.execute("""
        CREATE OR REPLACE TEMP TABLE sku_labels AS
        SELECT sku, arg_min(name, (-epoch_us(shipped_at), name)) AS name,
               coalesce(arg_min(category, (-epoch_us(shipped_at), category)), '未填写品类') AS category
        FROM sku_items GROUP BY sku
    """)


def calculate(con, days, *, date_basis="shipped", cond="", args=(), date_scope=None, product_line="", line_version=None):
    bounds = _prepare_items(con, days, date_basis, cond, args, date_scope, product_line, line_version)
    if bounds is None:
        return {"start": None, "end": None, "rows": [], "categories": [], "summary": None, "weekly": []}
    start, end = bounds
    _prepare_labels(con)
    sku_counts = dict(con.execute("""
        SELECT category, count(*) FROM sku_labels GROUP BY GROUPING SETS ((category),())
    """).fetchall())
    con.execute("""
        CREATE OR REPLACE TEMP TABLE sku_scoped AS
        SELECT i.* EXCLUDE (name,category), l.name, l.category
        FROM sku_items i JOIN sku_labels l USING (sku)
    """)
    cursor = con.execute(f"""
        SELECT grouping_id(category,sku) AS level, category, sku, max(name) AS name,
               sum(units)::BIGINT AS shipped,
               coalesce(sum(units) FILTER (WHERE paid),0)::BIGINT AS "paidShipped",
               coalesce(sum(units) FILTER (WHERE region='domestic'),0)::BIGINT AS domestic,
               coalesce(sum(units) FILTER (WHERE region='overseas'),0)::BIGINT AS overseas,
               count(DISTINCT fulfillment) AS fulfillments, {ORDER_COUNTS}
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
        row["skus"] = 1 if group == 0 else sku_counts[row["category"]]
        if group == 0:
            rows.append(row)
        elif group == 1:
            categories.append(row)
        else:
            summary = row
    weekly = con.execute(f"""
        SELECT time_bucket(INTERVAL '7 days', period_date, DATE '2000-01-02')::DATE::VARCHAR AS week, category,
               sum(units)::BIGINT AS shipped,
               coalesce(sum(units) FILTER (WHERE region='domestic'),0)::BIGINT AS domestic,
               coalesce(sum(units) FILTER (WHERE region='overseas'),0)::BIGINT AS overseas, {ORDER_COUNTS}
        FROM sku_scoped GROUP BY GROUPING SETS ((week,category),(week)) ORDER BY week
    """).fetchall()
    return {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None, "rows": rows, "categories": categories,
            "summary": summary, "weekly": [
                {"week": w, "category": c, "domestic": domestic, "overseas": overseas,
                 "unknown": shipped-domestic-overseas, "orders": orders, "splits": splits,
                 "splitRate": round(splits * 100 / orders, 1) if orders else None}
                for w, c, shipped, domestic, overseas, orders, splits in weekly]}


def selection(data, category, mode, query, sort, ascending, page, size):
    skus = [row for row in data["rows"] if not category or row["category"] == category]
    categories = [row for row in data["categories"] if not category or row["category"] == category]
    source = skus if mode == "sku" else categories
    source = [row for row in source if query in " ".join(
        str(row.get(key) or "") for key in ("sku", "name", "category")).casefold()]
    source.sort(key=lambda row: (row.get(sort) is None, (row.get(sort) or 0) * (1 if ascending else -1)))
    total = len(source)
    page = min(page, max(1, (total+size-1)//size))
    metrics = ("domestic", "splitRate", "shipped", "paidShipped")
    rank_limit = 20 if mode == "sku" else 10
    ranks = {}
    for metric in metrics:
        eligible = (row for row in (skus if mode == "sku" else categories)
                    if row[metric] is not None and (metric != "splitRate" or row["orders"] >= 100))
        ranks[metric] = sorted(eligible, key=lambda row: row[metric], reverse=True)[:rank_limit]
    top_domestic = sorted((row for row in skus if row["domestic"] > 0),
                          key=lambda row: (-row["domestic"], row["sku"]))[:3]
    weekly = [row for row in data["weekly"] if row["category"] == (category or None)]
    if not category:
        packaging = {row["week"]: row["domestic"] + row["overseas"] + row["unknown"]
                     for row in data["weekly"] if row["category"] == "包材半成品"}
        weekly = [{**row, "packaging": packaging[row["week"]]} if row["week"] in packaging else row for row in weekly]
    return {"start": data["start"], "end": data["end"], "stockAvailable": False,
            "summary": (categories[0] if categories else None) if category else data["summary"],
            "categories": [row["category"] for row in data["categories"]],
            "weekly": weekly,
            "compareSkus": [{"sku": row["sku"], "name": row["name"]} for row in top_domestic],
            "ranks": ranks, "rows": source[(page-1)*size:page*size], "total": total, "page": page, "size": size}


@lru_cache(maxsize=12)
def line_report(_snapshot, line_version, days, *, date_basis="shipped", cond="", args=(), date_scope=None,
                product_line="", category=""):
    if _snapshot and not (days or date_basis != "shipped" or cond or date_scope or product_line or category):
        cached = _prepared_report(report_snapshots.path_for(_snapshot, report_snapshots.PRODUCT_LINE, line_version))
        if cached is not None:
            return cached
    with core.duck() as con:
        return calculate_lines(con, line_version, days, date_basis=date_basis, cond=cond, args=args,
                               date_scope=date_scope, product_line=product_line, category=category)


def calculate_lines(con, line_version, days=0, *, date_basis="shipped", cond="", args=(), date_scope=None,
                    product_line="", category=""):
    bounds = _prepare_items(con, days, date_basis, cond, args, date_scope, product_line, line_version, include_line=True)
    if bounds is None:
        return {"start": None, "end": None, "rows": [], "categories": [], "summary": None}
    start, end = bounds
    _prepare_labels(con)
    categories = [name for name, in con.execute("SELECT DISTINCT category FROM sku_labels ORDER BY 1").fetchall()]
    restriction = "SEMI JOIN sku_labels l ON l.sku=i.sku AND l.category=?" if category else ""
    cursor = con.execute(f"""
        SELECT i.product_line AS "productLine", count(DISTINCT i.sku) AS skus,
               coalesce(sum(units),0)::BIGINT AS shipped,
               coalesce(sum(units) FILTER (WHERE region='overseas'),0)::BIGINT AS overseas,
               {ORDER_COUNTS}
        FROM sku_items i {restriction}
        GROUP BY GROUPING SETS ((i.product_line),())
        ORDER BY shipped DESC, i.product_line
    """, [category] if category else [])
    names = [field[0] for field in cursor.description]
    rows, summary = [], None
    for values in cursor.fetchall():
        row = dict(zip(names, values, strict=True))
        row["overseasRate"] = round(row["overseas"] * 100 / row["shipped"], 1) if row["shipped"] else None
        row["splitRate"] = round(row["splits"] * 100 / row["orders"], 1) if row["orders"] else None
        if row["productLine"] is None:
            summary = row
        else:
            rows.append(row)
    return {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None,
            "rows": rows, "categories": categories, "summary": summary}


def line_selection(data, query, sort, ascending, page, size):
    comparison = [row for row in data["rows"] if query in (
        "未匹配品线" if row["productLine"] == product_lines.UNMATCHED else row["productLine"].casefold())]
    rows = sorted(comparison, key=lambda row: (row.get(sort) is None, (row.get(sort) or 0) * (1 if ascending else -1)))
    total = len(rows)
    page = min(page, max(1, (total + size - 1) // size))
    return {**data, "comparison": comparison, "rows": rows[(page - 1) * size:page * size],
            "total": total, "page": page, "size": size}


def _advance(start, period, count):
    if period == "week":
        return start + timedelta(weeks=count)
    year, month = divmod(start.year * 12 + start.month - 1 + count, 12)
    return start.replace(year=year, month=month + 1, day=1)


@lru_cache(maxsize=48)
def trends(_snapshot, date_basis, through, period, sku_list, cond, args, end_limit=None,
           *, start_limit=None, months=(), weeks=(), product_line="", line_version=None):
    if not sku_list:
        return {"periods": [], "complete": [], "series": []}
    field = DATE_BASIS_FIELDS[date_basis]
    with core.duck() as con:
        facts = core.active_facts(core.order_facts(con))
        first, latest = con.execute(f"SELECT min({field})::DATE,max({field})::DATE FROM {facts} WHERE 签出时间 IS NOT NULL").fetchone()
        if latest is None:
            return {"periods": [], "complete": [], "series": []}
        through = min(through, latest) if through else latest
        limit = datetime.combine(through + timedelta(days=1),time.min)
        if end_limit:
            limit = min(limit, end_limit if isinstance(end_limit,datetime) else datetime.combine(end_limit,time.min))
        complete_before = min(limit.date(), latest)
        current = through - timedelta(days=(through.weekday()+1) % 7) if period == "week" else through.replace(day=1)
        slots = [_advance(current, period, i) for i in range(-7 if period == "week" else -5, 1)]
        lower = max(datetime.combine(first,time.min),
                    start_limit if isinstance(start_limit,datetime) else datetime.combine(start_limit or first,time.min))
        week_ranges = [REPORTING_WEEKS[week] for week in weeks]
        visible, complete = [], []
        for slot in slots:
            stop = _advance(slot,period,1)
            days = [(slot + timedelta(days=offset)) for offset in range((stop-slot).days)]
            selected = [day for day in days
                        if (not months or day.strftime('%Y-%m') in months)
                        and (not week_ranges or any(begin <= day < finish for begin, finish in week_ranges))]
            if any(datetime.combine(day + timedelta(days=1),time.min) > lower
                   and datetime.combine(day,time.min) < limit for day in selected):
                visible.append(slot)
                if len(selected) == len(days) and datetime.combine(slot,time.min) >= lower and stop <= complete_before:
                    complete.append(slot.isoformat())
        slots = visible
        if not slots:
            return {"periods": [], "complete": [], "series": []}
        bucket = f"time_bucket(INTERVAL '7 days',o.{field}::DATE,DATE '2000-01-02')" if period=="week" else f"date_trunc('month',o.{field})"
        line_join, line_args = product_lines.join(line_version, product_line)
        rows = con.execute(f"""
            SELECT upper(trim(s.sku)), {bucket}::DATE,
                   sum(s.数量)::BIGINT,
                   coalesce(sum(s.数量) FILTER (WHERE {warehouse_region('o.仓库')}='domestic'),0)::BIGINT
            FROM {facts} o JOIN v_order_sku s USING (履约单号)
            {line_join}
            WHERE o.签出时间 IS NOT NULL AND o.{field}>=? AND o.{field}<?
              AND s.数量>0 AND upper(trim(s.sku)) IN (SELECT unnest(?::VARCHAR[]))
              {_exclude_mainland_packaging(con)} {cond}
            GROUP BY 1,2
        """, [*line_args, max(lower,datetime.combine(slots[0],time.min)), limit, list(sku_list), *args]).fetchall()
    values = {(sku, start): (total, domestic) for sku, start, total, domestic in rows}
    series = []
    for sku in sku_list:
        records = []
        for slot in slots:
            total, domestic = values.get((sku,slot), (0,0))
            records.append({"total":total, "domestic":domestic,
                            "share":round(domestic * 100 / total, 1) if total else None})
        series.append({"sku":sku, "values":records})
    return {"periods":[slot.isoformat() for slot in slots], "complete":complete, "series":series}
