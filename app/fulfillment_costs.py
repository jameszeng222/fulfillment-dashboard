"""Fulfillment-cohort costs across channel and billing sources."""
from collections import OrderedDict, defaultdict
from concurrent.futures import Future
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from unicodedata import normalize
from uuid import uuid4

import duckdb
from fastapi import APIRouter, HTTPException, Query, Request, Response
import pandas as pd

from . import hub_fees, billing_worker, channel_groups, core, fee_snapshot, winit
from .filter_time import DATE_BASIS_FIELDS, DEFAULT_DATE_BASIS, REPORTING_WEEKS, DateBasis, time_bounds
from .pages_api import _cond
from .waybill import normalized
from .winit_analysis import days_between, money, period_bounds, period_series
from .winit_sync import BEIJING


router = APIRouter(prefix="/api/fulfillment-costs")
Dimension = Literal["lastmile", "channel", "group", "provider"]
CHANNEL_FIELDS = {"lastmile": "C端承运商", "channel": "当前渠道", "provider": "物流商"}
USD_CNY = Decimal("6.55")
USD_CURRENCIES = {"CNY", "USD"}
LEDGER_PREFETCH = 200


class FeeReportCache:
    """Share completed and concurrent reads for the same data version and filters."""

    def __init__(self, maxsize=32, max_age=300):
        self.maxsize = maxsize
        self.max_age = max_age
        self.completed = OrderedDict()
        self.running = {}
        self.lock = Lock()

    def get(self, key, build):
        with self.lock:
            saved = self._peek(key)
            if saved is not None:
                return saved
            future = self.running.get(key)
            owner = future is None
            if owner:
                future = self.running[key] = Future()
        if not owner:
            return future.result()
        try:
            result = build()
        except BaseException as error:
            with self.lock:
                self.running.pop(key)
                future.set_exception(error)
            raise
        with self.lock:
            self.completed[key] = (monotonic(), result)
            if len(self.completed) > self.maxsize:
                self.completed.popitem(last=False)
            self.running.pop(key)
            future.set_result(result)
        return result

    def peek(self, key):
        with self.lock:
            return self._peek(key)

    def _peek(self, key):
        saved = self.completed.pop(key, None)
        if saved is not None and monotonic() - saved[0] < self.max_age:
            self.completed[key] = saved
            return saved[1]
        return None


_report_cache = FeeReportCache()
_ledger_batches = FeeReportCache(max_age=120)


def fee_revision():
    def stamp(path, *, nonempty=False):
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        if nonempty and not info.st_size:
            return None
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    try:
        snapshot = core.snapshot_key()
    except OSError:
        return None
    ops = core.OPS_DB.resolve()
    billing = fee_snapshot.revisions()
    if billing is None:
        billing = stamp(ops), stamp(ops.with_name(ops.name + "-wal"), nonempty=True)
    return snapshot, ops, billing, datetime.now(BEIJING).date()


def usd_amount(amount, currency):
    if amount is None or currency not in USD_CURRENCIES:
        return None
    value = Decimal(amount)
    return value / USD_CNY if currency == "CNY" else value


def usd_summary(by_currency, billed):
    amounts = {}
    for field in ("net", "shipping"):
        values = [usd_amount(summary[field], code) for code, summary in by_currency.items()]
        valid = [value for value in values if value is not None]
        amounts[field] = sum(valid, Decimal(0)) if valid else None
    amounts["average"] = amounts["net"] / billed if billed and amounts["net"] is not None else None
    return {field: money(value) if value is not None else None for field, value in amounts.items()}


def fee_scope(con, facts, condition, args, basis, dimension, groups, *, audit=False, identifiers=False):
    from .yunexpress import eligible_sql
    yun = eligible_sql() if audit else "false"
    extra = ",o.订单号 AS erp_order,o.平台订单号 AS market_order,o.出库单号 AS warehouse_no" if identifiers else ""
    group_join = ""
    if dimension == "group":
        memberships = [(name, group["name"]) for group in groups for name in group["channels"]]
        con.register("fee_groups", pd.DataFrame(memberships, columns=["channel", "name"]).astype("string"))
        group_join = "LEFT JOIN fee_groups g ON g.channel=trim(o.当前渠道)"
        channel = "coalesce(g.name,'__ungrouped__')"
    else:
        channel = f"coalesce(nullif(trim(o.{CHANNEL_FIELDS[dimension]}),''),'__empty__')"
    con.execute(f"""CREATE TEMP TABLE scoped_orders AS
        SELECT o.履约单号 AS order_no, o.单号归一 AS tracking, o.快递单号 AS waybill,
               o.仓库 AS warehouse, o.平台 AS platform, {channel} AS channel,
               cast(o.{DATE_BASIS_FIELDS[basis]} AS DATE) AS order_day,
               contains(upper(coalesce(o.仓库,'')), 'WINIT') AS winit, ({yun}) AS yun{extra}
        FROM {facts} o {group_join} WHERE 1=1{condition}""", args)


def matched_ledger(con, facts):
    # Check uniqueness across all active orders, including those outside this page's filters.
    con.execute(f"""CREATE TEMP TABLE fee_registry AS
        SELECT 单号归一 AS tracking,count(*) AS occurrences FROM {facts}
        WHERE 单号归一<>'' GROUP BY 1""")
    con.execute("""CREATE TEMP TABLE fee_orders_by_tracking AS
        SELECT o.* FROM scoped_orders o JOIN fee_registry k USING (tracking)
        WHERE k.occurrences=1""")
    if core.managed_hub_site() and con.execute("SELECT current_database()").fetchone()[0] == "live_facts":
        con.execute("USE memory")
        con.execute("DETACH live_facts")
    # Requests share the DuckDB catalog even when their connections are separate.
    source = f"fees_{uuid4().hex}"
    path = core.OPS_DB.as_posix().replace("'", "''")
    con.execute(f"ATTACH '{path}' AS {source} (TYPE sqlite, READ_ONLY)")
    try:
        billing = fee_snapshot.revisions()
        if billing:
            snapshot = fee_snapshot.snapshot_path(billing[0])
            if snapshot.is_file():
                name = source + "_snapshot"
                filename = snapshot.as_posix().replace("'", "''")
                try:
                    con.execute(f"ATTACH '{filename}' AS {name} (READ_ONLY)")
                    try:
                        materialize_matched_fees(con, source, name)
                        return
                    finally:
                        con.execute(f"DETACH {name}")
                except (duckdb.IOException, duckdb.CatalogException):
                    # A new snapshot can replace this file while a request starts.
                    pass
        materialize_matched_fees(con, source)
    finally:
        con.execute(f"DETACH {source}")


def materialize_matched_fees(con, source, snapshot=None):
    aliases = f"SELECT * FROM {snapshot}.winit_aliases" if snapshot else fee_snapshot.package_aliases(source)
    # If both identifiers exist in WMS, suppress the conflicting association on both sides.
    con.execute(f"""CREATE OR REPLACE TEMP TABLE redirects AS
        SELECT a.*,r.tracking IS NULL AS safe FROM ({aliases}) a
        JOIN fee_registry t ON t.tracking=a.target LEFT JOIN fee_registry r ON r.tracking=a.original""")
    direct = fee_snapshot.associate_winit(source, scoped=True) if snapshot is None else f"""
        SELECT f.*,k.order_no,k.channel,k.order_day,k.waybill,k.warehouse,k.platform
        FROM {snapshot}.winit_resolved f JOIN fee_orders_by_tracking k USING (tracking)
        WHERE k.winit"""
    resolved = f"{snapshot}.winit_resolved" if snapshot else f"{source}.winit_fee"
    association = f"""
        SELECT d.* FROM ({direct}) d ANTI JOIN redirects a ON d.tracking=a.original
        UNION ALL
        SELECT f.*,k.order_no,k.channel,k.order_day,k.waybill,k.warehouse,k.platform
        FROM {resolved} f JOIN redirects a
          ON f.tracking=a.original AND f.outbound=a.outbound AND f.package=a.package
        JOIN fee_orders_by_tracking k ON k.tracking=a.target
        WHERE a.safe AND k.winit"""
    con.execute(f"""CREATE TEMP TABLE matched_fees AS
        WITH association AS ({association}), other AS (
            SELECT f.*,o.order_no AS resolved_order,o.channel,o.order_day,o.waybill,o.warehouse,o.platform
            FROM {source}.fulfillment_fee_ledger f JOIN scoped_orders o ON o.order_no=f.order_no
            WHERE f.order_no<>'' AND f.source<>'winit'
            UNION ALL
            SELECT f.*,o.order_no AS resolved_order,o.channel,o.order_day,o.waybill,o.warehouse,o.platform
            FROM {source}.fulfillment_fee_ledger f JOIN fee_orders_by_tracking o USING (tracking)
            WHERE f.order_no='' AND f.source<>'winit'
        )
        SELECT 'winit' AS source,f.id,f.order_no,f.outbound,f.package,f.waybill,f.warehouse,f.platform,
            f.charge,f.name,cast(f.amount AS DECIMAL(38,12)) AS amount,f.amount AS raw_amount,
            f.currency,f.charged_at,f.adjustment,f.channel,f.order_day,f.tracking AS billing_tracking
        FROM association f
        UNION ALL
        SELECT source,id,resolved_order,outbound,package,waybill,warehouse,platform,charge,name,
            cast(amount AS DECIMAL(38,12)),amount,currency,charged_at,adjustment,channel,order_day,tracking FROM other""")


def aligned_filters(currency, charge, channel_key):
    terms, args = [], []
    if currency:
        terms.append("currency=?")
        args.append(currency)
    codes = core.filter_values(charge)
    if codes:
        terms.append("charge IN (SELECT unnest(?))")
        args.append(codes)
    if channel_key:
        terms.append("channel=?")
        args.append(channel_key)
    return (" WHERE " + " AND ".join(terms) if terms else ""), args


def fee_currency_totals(con, where, args):
    paid, paid_usd = {}, {}
    by_channel = defaultdict(dict)
    last_mile = ",".join("?" for _ in winit.LAST_MILE_CHARGES)
    rows = con.execute(f"""WITH per_order AS (
            SELECT channel,currency,order_no,sum(amount) AS net,
                sum(amount) FILTER (WHERE (source='winit' AND charge IN ({last_mile})) OR charge='last_mile') AS shipping
            FROM matched_fees{where} GROUP BY channel,currency,order_no
        )
        SELECT channel,currency,count(DISTINCT order_no),
            count(DISTINCT order_no) FILTER (WHERE currency IN ('CNY','USD')),sum(net),sum(shipping)
        FROM per_order
        GROUP BY GROUPING SETS ((channel,currency),(channel),(currency),())
        ORDER BY currency""", [*sorted(winit.LAST_MILE_CHARGES), *args]).fetchall()
    for channel, currency, billed, billed_usd, net, shipping in rows:
        if currency is None:
            paid[channel] = billed
            paid_usd[channel] = billed_usd
        else:
            by_channel[channel][currency] = {
                "net": money(net), "average": money(net / billed),
                "shipping": money(shipping) if shipping is not None else None,
            }
    return paid, paid_usd, by_channel


def add_fee_prices(schedule, coverage, billed, price_filter):
    start, end, month, week = price_filter
    lower, upper = time_bounds(start, end)
    if isinstance(lower, datetime):
        lower = lower.date() + timedelta(days=int(lower.time() != time.min))
    if isinstance(upper, datetime):
        upper = upper.date()
    lower = lower or min(coverage)
    upper = upper or max(coverage) + timedelta(days=1)
    months = set(core.filter_values(month))
    weeks = [REPORTING_WEEKS[key] for key in core.filter_values(week)]
    today = datetime.now(BEIJING).date()

    for period, rows in schedule.items():
        samples = defaultdict(lambda: [0, 0])
        for day, count in coverage.items():
            counts = samples[period_bounds(day, period)[0]]
            counts[0] += count
            counts[1] += billed.get(day, 0)
        previous = None
        for row in rows:
            first, last = date.fromisoformat(row["start"]), date.fromisoformat(row["end"])
            full = lower <= first and last < min(upper, today) and all(
                (not months or day.strftime("%Y-%m") in months) and
                (not weeks or any(begin <= day < finish for begin, finish in weeks))
                for day in days_between(first, last)
            )
            orders, paid = samples[first]
            average = Decimal(row["amount"]) / paid if paid else None
            delta = average - previous if full and average is not None and previous is not None else None
            change = round(float(delta * 100 / abs(previous)), 2) if delta is not None and previous else None
            row.update(orders=orders, billed=paid, pricePartial=not full,
                       average=money(average) if average is not None else None,
                       averageDelta=money(delta) if delta is not None else None, averageChange=change)
            previous = average if full else None


def fee_trends(con, where, args, channel_key, price_filter):
    coverage = dict(con.execute("""SELECT order_day,count(*) FROM scoped_orders
        WHERE order_day IS NOT NULL AND (?='' OR channel=?) GROUP BY 1""", [channel_key, channel_key]).fetchall())
    if not coverage:
        return None, None, {}, None
    amounts, covered, breakdown = defaultdict(dict), defaultdict(set), defaultdict(list)
    for currency, day, amount, billed in con.execute(f"""SELECT currency,order_day,sum(amount),count(DISTINCT order_no)
        FROM matched_fees{where} GROUP BY 1,2""", args).fetchall():
        if day is not None:
            amounts[currency][day] = amount
            if coverage.get(day) == billed:
                covered[currency].add(day)
    usd_charges, charge_names = defaultdict(Decimal), {}
    for currency, code, name, amount in con.execute(f"""SELECT currency,charge,max(name),sum(amount)
        FROM matched_fees{where} GROUP BY 1,2 ORDER BY abs(sum(amount)) DESC,2""", args).fetchall():
        breakdown[currency].append({"code": code, "name": name or code, "amount": money(amount)})
        converted = usd_amount(amount, currency)
        if converted is not None:
            usd_charges[code] += converted
            charge_names[code] = max(charge_names.get(code, ""), name or code)
    first, last = min(coverage), max(coverage)
    trends = {currency: {"breakdown": breakdown[currency],
                         "schedule": period_series(first, last, series, covered[currency])}
              for currency, series in amounts.items()}
    usd_days = defaultdict(Decimal)
    for currency in amounts.keys() & USD_CURRENCIES:
        for day, value in amounts[currency].items():
            usd_days[day] += usd_amount(value, currency)
    usd_report = None
    if usd_days:
        condition = " AND " if where else " WHERE "
        billed_usd, billed_by_charge = {}, {}
        for by_charge, day, code, count in con.execute(f"""SELECT grouping(order_day),order_day,charge,count(DISTINCT order_no)
            FROM matched_fees{where}{condition}currency IN ('CNY','USD')
            GROUP BY GROUPING SETS ((order_day),(charge))""", args).fetchall():
            if by_charge:
                billed_by_charge[code] = count
            else:
                billed_usd[day] = count
        covered_usd = {day for day, count in billed_usd.items() if coverage.get(day) == count}
        usd_breakdown = []
        for code, value in sorted(usd_charges.items(), key=lambda row: (-abs(row[1]), row[0])):
            billed = billed_by_charge.get(code, 0)
            usd_breakdown.append({"code": code, "name": charge_names[code], "amount": money(value),
                                  "billed": billed, "average": money(value / billed) if billed else None})
        usd_report = {"schedule": period_series(first, last, usd_days, covered_usd),
                      "breakdown": usd_breakdown}
        if channel_key:
            add_fee_prices(usd_report["schedule"], coverage, billed_usd, price_filter)
    return first, last, trends, usd_report


@router.get("/initial")
def preview(request: Request, response: Response):
    from .fee_initial import SUMMARY_FIELDS
    if not core.managed_hub_site() or not winit.private_read(request, response):
        raise HTTPException(404)
    home = hub_fees.read()
    if not home:
        return {"status":"pending"}
    keys = (*SUMMARY_FIELDS, "channels", "status", "feeSnapshotAt", "billingRanges")
    return {key:home[key] for key in keys}


@router.get("")
def analysis(request: Request, response: Response, month: str = "", wh: str = "", pf: str = "",
             cr: str = "", cn: str = "", start: str = "", end: str = "", lastmile: str = "",
             channel: str = "", week: str = "", date_basis: DateBasis = DEFAULT_DATE_BASIS, channel_group: str = "",
             q: str = Query("", max_length=120), dimension: Dimension = "lastmile",
             currency: str = Query("", max_length=8), charge: str = Query("", max_length=1500),
             channel_key: str = Query("", max_length=400), ledger_only: bool = False,
             page: int = Query(1, ge=1), size: int = Query(40, ge=1, le=100),
             detail_q: Annotated[str, Query(max_length=120)] = "",
             detail_pf: Annotated[str, Query(max_length=2000)] = "",
             detail_charge: Annotated[str, Query(max_length=1500)] = "",
             detail_source: Annotated[str, Query(max_length=200)] = "",
             detail_start: str = "", detail_end: str = "",
             fee_version: Annotated[str, Query(pattern=r"^(?:[0-9a-f]{32})?$")] = "",
             ledger_version: Annotated[str, Query(pattern=r"^(?:[0-9a-f]{32})?$", max_length=32)] = ""):
    if not winit.private_read(request, response):
        return {"status": "restricted"}
    basis = date_basis or DEFAULT_DATE_BASIS
    hub = core.managed_hub_site()
    home = hub_fees.read() if hub else None
    generation = (home or {}).get("feeVersion")
    detail = (detail_q,detail_pf,detail_charge,detail_source,detail_start,detail_end)
    detail = detail if ledger_only and any(detail) else None
    if detail:
        time_bounds(detail_start,detail_end)
    if ledger_only and fee_version and hub:
        generation = fee_version
        if not hub_fees.filter_path(generation).is_file():
            raise HTTPException(409, "费用数据已更新，请刷新履约费用后重试。")
    if generation and not hub_fees.filter_path(generation).is_file():
        generation = None
    revision = ("fee",generation) if generation else fee_revision()
    groups = []
    if channel_group or dimension == "group":
        with core.ops() as db:
            groups = channel_groups.load(db)["groups"]
    selection = channel_groups.filter_values(channel_group, groups)
    condition, args = _cond(month, wh, pf, cr, cn, start=start, end=end, q=q,
                            lastmile=lastmile, channel=channel, week=week, date_basis=basis,
                            require_time=True, group_selection=selection)
    price_filter = (start, end, month, week)
    group_key = tuple((group["name"], tuple(group["channels"])) for group in groups)
    scope = (condition, tuple(args), basis, dimension, group_key, price_filter, currency, charge, channel_key)

    if detail:
        scope += (detail,)

    def compute():
        operation = "费用明细" if ledger_only else "费用报表"
        try:
            inputs = (condition, args, basis, dimension, groups, currency, charge, channel_key,
                      price_filter, ledger_only, page, size)
            if generation:
                return fee_report(*inputs, generation=generation, detail=detail)
            if detail:
                return billing_worker.run(operation, fee_report, *inputs, False, None, None, detail)
            return billing_worker.run(operation, fee_report, *inputs)
        except billing_worker.BillingWorkerUnavailable:
            raise HTTPException(503, "费用计算暂时无法读取，请重试。") from None

    result = None
    if (core.managed_hub_site() and not ledger_only and (page,size)==(1,40)
            and basis==DEFAULT_DATE_BASIS and dimension=="lastmile" and currency=="all"
            and not any((month, wh, pf, cr, cn, start, end, lastmile, channel, week, channel_group,
                         q, charge, channel_key))):
        result = home
    if ledger_only and ledger_version and not detail:
        batch = _ledger_batches.peek((scope, size, ledger_version))
        if batch is not None:
            result = prefetched_page(batch, page, size)
        if result is None and not generation:
            # The next batch comes with its own totals when the displayed version has expired.
            ledger_only = False
    if result is None:
        if revision is None:
            result = compute()
        else:
            versioned = revision, scope
            if ledger_only:
                summary = _report_cache.peek((versioned, False, 1, size))
                if summary is not None:
                    result = prefetched_page(summary, page, size)
            elif (page, size) != (1, 40):
                summary = _report_cache.peek((versioned, False, 1, 40))
                if summary is not None and (page_result := prefetched_page(summary, page, size)) is not None:
                    result = {**summary, **page_result}
            if result is None:
                result = _report_cache.get((versioned, ledger_only, page, size), compute)
    if not ledger_only and "_prefetch" in result:
        ledger_version = result["_ledger_version"]
        _ledger_batches.get((scope, size, ledger_version), lambda: result)
    payload = {name: value for name, value in result.items() if not name.startswith("_")}
    if ledger_version:
        payload["ledgerVersion"] = ledger_version
    if core.managed_hub_site() and not ledger_only and "billingRanges" not in payload:
        if home:
            payload["billingRanges"] = home["billingRanges"]
            if generation:
                payload["feeSnapshotAt"] = home["feeSnapshotAt"]
                payload["feeVersion"] = generation
    return {**payload, "now": core.now_iso()}


def prefetched_page(report, page, size):
    total = report["total"]
    page = min(page, max(1, (total + size - 1) // size))
    start, end = (page - 1) * size, min(page * size, total)
    rows = report.get("_prefetch", ())
    offset = report.get("_prefetch_offset", 0)
    if start < offset or end > offset + len(rows):
        return None
    return {"status": "ready", "rows": rows[start-offset:end-offset],
            "total": total, "page": page, "currency": report["currency"]}


def warm_default_report(revision, *, publish=None):
    """Use the same cache entry as the initial unfiltered page."""
    basis = DEFAULT_DATE_BASIS
    condition, args = _cond("", "", "", "", "", date_basis=basis, require_time=True)
    price_filter = ("", "", "", "")
    scope = (condition, tuple(args), basis, "lastmile", (), price_filter, "all", "", "")
    if core.managed_hub_site():
        # Never reuse a request-time result without the daily coverage breakdown.
        return fee_report(condition, args, basis, "lastmile", [], "all", "", "", price_filter,
                          False, 1, 40, audit=True, publish=publish)
    return _report_cache.get(((revision, scope), False, 1, 40), lambda: billing_worker.run(
        "默认费用汇总预生成", fee_report, condition, args, basis, "lastmile", [], "all", "", "", price_filter, False, 1, 40))


def published_lines(con, ledger_only, search=False):
    # Page through a view so a detail-only search never materialises all ledger rows.
    kind = "VIEW" if ledger_only else "TABLE"
    extra = ",o.erp_order,o.market_order,o.warehouse_no,o.tracking" if search else ""
    con.execute(f"""CREATE TEMP {kind} matched_fees AS SELECT f.*,cast(f.raw_amount AS DECIMAL(38,12)) AS amount,
        o.waybill,o.warehouse,o.platform,o.channel,o.order_day{extra}
        FROM published.lines f JOIN scoped_orders o USING(order_no)""")


def detail_filter(where, args, filters):
    query, platform, charge, source, start, end = filters
    terms, extra = [], []
    for key, value in (("platform",platform),("charge",charge),("source",source)):
        codes = core.filter_values(value)
        if codes:
            terms.append(f"{key} IN (SELECT unnest(?::VARCHAR[]))")
            extra.append(codes)
    for op, bound in zip((">=", "<"), time_bounds(start,end)):
        if bound is not None:
            terms.append(f"(try_cast(charged_at AS TIMESTAMPTZ) AT TIME ZONE 'Asia/Shanghai') {op} ?")
            extra.append(bound)
    q = normalize("NFKC",query).strip().upper()
    if q:
        keys = ("order_no","erp_order","market_order","warehouse_no","waybill","outbound","package","id")
        options = [f"contains(upper({key}), ?)" for key in keys]
        extra.extend([q]*len(keys))
        number = normalized(q)
        if number:
            options.extend(["contains(tracking, ?)","contains(billing_tracking, ?)"])
            extra.extend([number,number])
        terms.append("("+" OR ".join(options)+")")
    if terms:
        where += (" AND " if where else " WHERE ") + " AND ".join(terms)
    return where, [*args,*extra]


def fee_report(condition, args, basis, dimension, groups, currency, charge, channel_key, price_filter,
               ledger_only, page, size, audit=False, publish=None, generation=None, detail=None):
    with (hub_fees.filter_reader(generation) if generation else hub_fees.reader()) as con:
        facts = "published.orders" if generation else core.active_facts(core.order_facts(con))
        if publish:
            hub_fees.capture_orders(con,facts,publish)
            # Also retain paid/created orders without a dispatch time for other date bases.
            condition, args = "", ()
        fee_scope(con, facts, condition, args, basis, dimension, groups, audit=audit,
                  identifiers=bool(detail))
        if generation:
            published_lines(con, ledger_only, bool(detail))
        else:
            matched_ledger(con, facts)
            con.execute("DROP TABLE IF EXISTS fee_orders_by_tracking")
            if publish:
                hub_fees.capture_lines(con)
            if audit:
                integrity = hub_fees.integrity(con)
            con.execute("DROP TABLE fee_registry")
            con.execute("DROP TABLE redirects")
            if detail:
                con.execute("ALTER TABLE matched_fees RENAME TO live_lines")
                con.execute("""CREATE TEMP VIEW matched_fees AS SELECT f.*,o.erp_order,o.market_order,
                    o.warehouse_no,o.tracking FROM live_lines f JOIN scoped_orders o USING(order_no)""")
        currencies = [] if ledger_only and currency else [row[0] for row in con.execute("""SELECT currency FROM matched_fees
            WHERE currency<>'' GROUP BY currency ORDER BY count(*) DESC,currency""").fetchall()]
        currency = currency or (currencies[0] if currencies else "")
        selection_currency = "" if currency == "all" else currency
        where, selected = aligned_filters(selection_currency, charge, channel_key)
        if detail:
            con.execute("SET TimeZone='Asia/Shanghai'")
            where, selected = detail_filter(where, selected, detail)
        source_table = "matched_fees"
        if detail and len(detail[0].strip()) >= 6:
            # Reuse selective matches for both the count and sorted page.
            con.execute("CREATE TEMP TABLE detail_hits AS SELECT * FROM matched_fees" + where, selected)
            source_table, where, selected = "detail_hits", "", []
        total = con.execute(f"SELECT count(*) FROM {source_table}" + where, selected).fetchone()[0]
        page = min(page, max(1, (total + size - 1) // size))
        batch_pages = LEDGER_PREFETCH // size if not ledger_only else 1
        offset = ((page - 1) // batch_pages) * batch_pages * size
        start = (page - 1) * size - offset
        ledger = con.execute(f"""SELECT source,order_no,outbound,package,waybill,warehouse,platform,charge,name,
          raw_amount AS amount,currency,charged_at,adjustment,channel FROM {source_table}{where}
              ORDER BY charged_at DESC,source,id LIMIT ? OFFSET ?""", [*selected, batch_pages * size, offset])
        columns = [item[0] for item in ledger.description]
        rows = [dict(zip(columns,row)) for row in ledger.fetchall()]
        for row in rows:
            converted = usd_amount(row["amount"], row["currency"])
            row["amountUsd"] = money(converted) if converted is not None else None
        result = {"status": "ready", "rows": rows[start:start+size], "total": total, "page": page, "currency": currency}
        if audit:
            result["_fee_integrity"] = integrity
        if ledger_only:
            return result
        result.update(_prefetch=rows, _prefetch_offset=offset, _ledger_version=uuid4().hex)
        scopes = con.execute("""SELECT channel,count(*) AS orders FROM scoped_orders
            GROUP BY 1 ORDER BY 2 DESC,1""").fetchall()
        paid, paid_usd, amounts = fee_currency_totals(con, where, selected)
        channels = []
        for key, orders in scopes:
            if channel_key and key != channel_key:
                continue
            by_currency = amounts.get(key, {})
            single = by_currency.get(selection_currency, {})
            channels.append({"key":key, "orders":orders, "billed":paid.get(key, 0),
                             "amount":single.get("net"), "average":single.get("average"), "byCurrency":by_currency,
                             "usd":usd_summary(by_currency, paid_usd.get(key, 0))})
        charge_where, charge_args = aligned_filters(selection_currency, "", channel_key)
        options = [{"charge":code, "name":name, "rows":count} for code,name,count in con.execute(
            f"SELECT charge,max(name),count(*) FROM matched_fees{charge_where} GROUP BY 1 ORDER BY 2,1",charge_args).fetchall()]
        first, last, trends, usd_trend = fee_trends(con, where, selected, channel_key, price_filter)
    totals = amounts.get(None, {})
    single = totals.get(selection_currency, {})
    only_trend = trends.get(selection_currency, {"breakdown": [], "schedule": {"day":[], "week":[], "month":[]}})
    return {**result, "start":str(first) if first else None, "end":str(last) if last else None,
            "currencies":currencies, "channels":channels, "channelKey":channel_key,
            "channelOptions":[key for key, _ in scopes], "charges":options,
            "orders":sum(row["orders"] for row in channels), "billed":paid.get(None, 0),
            "net":single.get("net"), "shipping":single.get("shipping"), "average":single.get("average"),
            "byCurrency":totals, "trends":trends,
            "usd":usd_summary(totals, paid_usd.get(None, 0)), "usdTrend":usd_trend,
            "usdCny":money(USD_CNY), "unconvertedCurrencies":sorted(totals.keys() - USD_CURRENCIES), **only_trend}
