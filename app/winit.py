"""Local WINIT billing and inventory reads. The integration never calls WINIT from a page request."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import os
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response

from . import core


router = APIRouter(prefix="/api/winit")
CONFIG_KEYS = ("APP_KEY", "TOKEN", "PLATFORM", "CLIENT_ID", "CLIENT_SECRET", "WAREHOUSES")
AGE_BUCKETS = ((0, 30), (31, 60), (61, 90), (91, 180), (181, None))
AGE_BAND_SQL = "CASE WHEN age<=30 THEN 0 WHEN age<=60 THEN 1 WHEN age<=90 THEN 2 WHEN age<=180 THEN 3 ELSE 4 END"
LAST_MILE_CHARGES = {"1000010", "1063247"}  # 最后一公里派送费及其旺季费用
SYNC_INTERVALS = {"fees": 900, "outbounds": 14400, "stock": 1800, "age": 21600}

SCHEMA = """
CREATE TABLE IF NOT EXISTS winit_sync_state (
    dataset TEXT PRIMARY KEY, synced_at TEXT, error TEXT, snapshot_day TEXT
);
CREATE TABLE IF NOT EXISTS winit_backfill_plan (
    dataset TEXT PRIMARY KEY, start_day TEXT NOT NULL, end_day TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS winit_sync_day (
    dataset TEXT NOT NULL, day TEXT NOT NULL, rows INTEGER, attempted_at TEXT NOT NULL,
    PRIMARY KEY(dataset, day)
);
CREATE TABLE IF NOT EXISTS winit_periodic_sync (
    dataset TEXT PRIMARY KEY, started_at TEXT NOT NULL, succeeded_at TEXT, next_at TEXT,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS winit_account (id INTEGER PRIMARY KEY CHECK (id=1), identity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS winit_fee (
    id TEXT PRIMARY KEY, outbound TEXT NOT NULL, package TEXT NOT NULL, tracking TEXT NOT NULL,
    charge TEXT NOT NULL, name TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL,
    charged_at TEXT NOT NULL, adjustment INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS winit_fee_tracking ON winit_fee(tracking);
CREATE INDEX IF NOT EXISTS winit_fee_outbound ON winit_fee(outbound);
CREATE INDEX IF NOT EXISTS winit_fee_charged_at ON winit_fee(charged_at);
CREATE TABLE IF NOT EXISTS fulfillment_fee_ledger (
    source TEXT NOT NULL, id TEXT NOT NULL, order_no TEXT NOT NULL DEFAULT '',
    outbound TEXT NOT NULL DEFAULT '', package TEXT NOT NULL DEFAULT '', tracking TEXT NOT NULL DEFAULT '',
    charge TEXT NOT NULL, name TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL,
    charged_at TEXT NOT NULL, adjustment INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(source,id)
);
CREATE INDEX IF NOT EXISTS fulfillment_fee_order_no ON fulfillment_fee_ledger(order_no);
CREATE INDEX IF NOT EXISTS fulfillment_fee_tracking ON fulfillment_fee_ledger(tracking);
CREATE TABLE IF NOT EXISTS fee_first_seen (
    source TEXT NOT NULL, reference TEXT NOT NULL, seen_at INTEGER NOT NULL,
    PRIMARY KEY(source,reference)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS yunexpress_fee_check (
    tracking TEXT PRIMARY KEY, checked_at INTEGER NOT NULL, next_check INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS winit_package (
    outbound TEXT NOT NULL, package TEXT NOT NULL, tracking TEXT NOT NULL,
    PRIMARY KEY(outbound, package, tracking)
);
CREATE INDEX IF NOT EXISTS winit_package_tracking ON winit_package(tracking);
CREATE TABLE IF NOT EXISTS winit_stock (
    day TEXT NOT NULL, warehouse TEXT NOT NULL, warehouse_name TEXT NOT NULL,
    sku TEXT NOT NULL, name TEXT NOT NULL, specification TEXT NOT NULL, returns TEXT NOT NULL,
    onhand INTEGER, available INTEGER, pending INTEGER, frozen INTEGER, inbound INTEGER, doi REAL,
    PRIMARY KEY(day, warehouse, sku, specification, returns)
);
CREATE TABLE IF NOT EXISTS winit_age (
    day TEXT NOT NULL, warehouse TEXT NOT NULL, warehouse_name TEXT NOT NULL,
    sku TEXT NOT NULL, name TEXT NOT NULL, barcode TEXT NOT NULL, shelved TEXT NOT NULL,
    age INTEGER NOT NULL, units INTEGER NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL,
    adjustment INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS winit_age_day ON winit_age(day, warehouse);
CREATE TABLE IF NOT EXISTS winit_age_daily (
    day TEXT NOT NULL, warehouse TEXT NOT NULL, warehouse_name TEXT NOT NULL,
    band INTEGER NOT NULL, currency TEXT NOT NULL, row_count INTEGER NOT NULL, regular_rows INTEGER NOT NULL,
    units INTEGER NOT NULL, amount TEXT NOT NULL,
    PRIMARY KEY(day, warehouse, band, currency)
);
"""


def config_path():
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "FulfillmentMonitorCloud" / "winit.dpapi" if base else None


def configured():
    path = config_path()
    return all(core.setting(f"WINIT_{key}") for key in CONFIG_KEYS) or bool(path and path.is_file())


def init_store():
    with core.ops() as db:
        db.executescript(SCHEMA)


class AgeAmountSum:
    def __init__(self):
        self.total = Decimal(0)

    def step(self, value):
        self.total += Decimal(value)

    def finalize(self):
        return format(self.total, "f")


def age_daily_query(db, where, args):
    db.create_aggregate("age_amount_sum", 1, AgeAmountSum)
    return db.execute(f"""SELECT day, warehouse, max(warehouse_name) AS warehouse_name,
        {AGE_BAND_SQL} AS band, currency, count(*) AS row_count,
        count(*) FILTER (WHERE adjustment=0) AS regular_rows,
        coalesce(sum(units) FILTER (WHERE adjustment=0),0) AS units,
        coalesce(age_amount_sum(amount) FILTER (WHERE adjustment=0),'0') AS amount
        FROM winit_age WHERE {where} GROUP BY day, warehouse, band, currency""", args)


def refresh_age_daily(db, day):
    rows = age_daily_query(db, "day=?", (day,)).fetchall()
    db.execute("DELETE FROM winit_age_daily WHERE day=?", (day,))
    db.executemany("INSERT INTO winit_age_daily VALUES (?,?,?,?,?,?,?,?,?)", rows)


def warm_age_daily():
    with core.ops() as db:
        pending = db.execute("""SELECT DISTINCT day FROM winit_age
            WHERE day NOT IN (SELECT DISTINCT day FROM winit_age_daily)""").fetchall()
    for (day,) in pending:
        with core.ops() as db:
            db.execute("BEGIN IMMEDIATE")
            refresh_age_daily(db, day)


def sync_state(db, dataset):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='winit_sync_state'").fetchone()
    row = db.execute("SELECT synced_at, error FROM winit_sync_state WHERE dataset=?", (dataset,)).fetchone() if exists else None
    return {"syncedAt": row["synced_at"], "syncFailed": bool(row["error"])} if row else {
        "syncedAt": None, "syncFailed": False,
    }


def private_read(request, response):
    response.headers["Cache-Control"] = "private, no-store"
    user = core.require_reader(request)
    return not user.get("preview")


def history_progress(db):
    return [dict(row) for row in db.execute("""SELECT p.dataset,p.start_day,p.end_day,
        CAST(julianday(p.end_day)-julianday(p.start_day)+1 AS INTEGER) AS days,
        count(d.rows) AS completed,sum(d.day IS NOT NULL AND d.rows IS NULL) AS retrying,
        coalesce(sum(d.rows),0) AS rows,min(CASE WHEN d.rows IS NOT NULL THEN d.day END) AS oldest,
        max(CASE WHEN d.rows IS NOT NULL THEN d.attempted_at END) AS last_completed_at
        FROM winit_backfill_plan p LEFT JOIN winit_sync_day d
        ON d.dataset=p.dataset AND d.day BETWEEN p.start_day AND p.end_day
        GROUP BY p.dataset ORDER BY p.dataset""")]


@router.get("/sync-status")
def sync_status(request: Request, response: Response):
    if not private_read(request, response):
        return {"status": "restricted"}
    with core.ops() as db:
        db.execute("BEGIN")
        periodic = {row["dataset"]: dict(row) for row in db.execute("SELECT * FROM winit_periodic_sync")}
        snapshots = {row["dataset"]: row["snapshot_day"]
                     for row in db.execute("SELECT dataset,snapshot_day FROM winit_sync_state")}
        history = history_progress(db)
        age_day = snapshots.get("age")
        age = db.execute("""SELECT count(*) AS rows,count(DISTINCT warehouse) AS warehouses
            FROM winit_age WHERE day=?""", (age_day,)).fetchone() if age_day else None
    schedule = []
    ready = configured()
    for dataset, seconds in SYNC_INTERVALS.items():
        row = periodic.get(dataset, {})
        schedule.append({"dataset": dataset, "intervalMinutes": seconds // 60,
                         "status": row.get("status", "waiting") if ready else "unconfigured",
                         "lastSuccessAt": row.get("succeeded_at"), "startedAt": row.get("started_at"),
                         "nextAt": row.get("next_at"), "dataDate": snapshots.get(dataset)})
    return {"status": "ready", "now": core.now_iso(), "schedule": schedule, "history": history,
            "age": {"date": age_day, **dict(age)} if age else None}


def active_tracking_numbers(numbers):
    if not numbers:
        return set()
    with core.duck() as facts:
        orders = core.active_facts(core.order_facts(facts))
        return {r[0] for r in facts.execute(
            f"SELECT 单号归一 FROM {orders} WHERE 单号归一 IN (SELECT unnest(?::VARCHAR[]))",
            [list(numbers)]).fetchall()}


def exact_aliases(db, document, links, rows, target):
    # Mirror fee_snapshot.package_aliases on the small, indexed document lookup.
    packages = defaultdict(set)
    for link in links:
        packages[link["package"]].add(link["tracking"])
    aliases = set()
    for row in rows:
        number, package = row["tracking"], row["package"]
        if not number or number == target or not package or packages[package] != {target}:
            continue
        if db.execute("SELECT 1 FROM winit_package WHERE tracking=? LIMIT 1", (number,)).fetchone():
            continue
        if db.execute("""SELECT 1 FROM winit_fee WHERE tracking=? AND
                      (outbound<>? OR package<>?) LIMIT 1""", (number, document, package)).fetchone():
            continue
        aliases.add(number)
    return aliases


def fees_for_tracking(db, tracking):
    """Attribute shipment fees once. A document-level fee on multiple packages stays shared."""
    packages = db.execute("SELECT outbound FROM winit_package WHERE tracking=?", (tracking,)).fetchall()
    documents = {row["outbound"] for row in packages}
    if len(documents) > 1:
        return {"status": "ambiguous"}
    document = next(iter(documents), "")
    links = db.execute("SELECT package,tracking FROM winit_package WHERE outbound=?", (document,)).fetchall() if document else []
    rows = db.execute("""
        SELECT * FROM winit_fee WHERE tracking=? OR (?<>'' AND outbound=?)
        ORDER BY charged_at DESC, id
    """, (tracking, document, document)).fetchall()
    if any(row["outbound"] and document and row["outbound"] != document for row in rows):
        return {"status": "ambiguous"}
    if not document:
        candidates = {row["outbound"] for row in rows if row["outbound"]}
        if len(candidates) > 1:
            return {"status": "ambiguous"}
        document = next(iter(candidates), "")
    if not links and document:
        unresolved = db.execute("SELECT 1 FROM winit_fee WHERE outbound=? AND tracking='' LIMIT 1", (document,)).fetchone()
    else:
        unresolved = None
    aliases = exact_aliases(db, document, links, rows, tracking)
    if len(aliases) > 1 or active_tracking_numbers(aliases):
        return {"status": "ambiguous"}
    if not links and document:
        # Direct number may also be a billing alias of another active order.
        other = db.execute("SELECT package,tracking FROM winit_package WHERE outbound=?", (document,)).fetchall()
        targets = {link["tracking"] for link in other if link["tracking"] and
                   tracking in exact_aliases(db, document, other, rows, link["tracking"])}
        if active_tracking_numbers(targets):
            return {"status": "ambiguous"}
    totals, shipping, entries, seen = defaultdict(Decimal), defaultdict(Decimal), [], []
    for row in rows:
        matching = [link for link in links if not row["package"] or link["package"] == row["package"]]
        related = {link["tracking"] for link in matching}
        direct = row["tracking"] == tracking or row["tracking"] in aliases
        if not direct and (row["tracking"] or tracking not in related):
            continue
        shared = not direct and (
            related != {tracking} or (not row["package"] and len({link["package"] for link in matching}) > 1)
        )
        if not shared:
            stamp = db.execute("SELECT seen_at FROM fee_first_seen WHERE source='winit' AND reference=?",
                               (row["id"],)).fetchone()
            seen.append(stamp[0] if stamp else None)
            amount = Decimal(row["amount"])
            totals[row["currency"]] += amount
            if row["charge"] in LAST_MILE_CHARGES:
                shipping[row["currency"]] += amount
        entries.append({"source": "winit", "name": row["name"], "amount": row["amount"], "currency": row["currency"],
                        "chargedAt": row["charged_at"], "package": row["package"], "shared": shared,
                        "adjustment": bool(row["adjustment"])})
    status = "billed" if totals else "shared" if entries or unresolved else "unbilled" if document else "unmatched"
    return {"status": status, "outbound": document, "rows": entries,
            "firstSeen": min(seen) if seen and all(seen) else None,
            "totals": {key: format(value, "f") for key, value in sorted(totals.items())},
            "shipping": {key: format(value, "f") for key, value in sorted(shipping.items())}}


@router.get("/orders/{order_no}/fees")
def order_fees(order_no: str, request: Request, response: Response):
    if not private_read(request, response):
        return {"status": "restricted"}
    with core.duck() as db:
        facts = core.active_facts(core.order_facts(db))
        row = db.execute(f"SELECT 仓库, 单号归一, 签出时间 FROM {facts} WHERE 履约单号=?", (order_no,)).fetchone()
        if not row:
            return {"status": "not_applicable"}
        winit_order = "WINIT" in str(row[0] or "").upper()
        tracking = row[1]
        ambiguous = False
        if tracking:
            count = db.execute(f"SELECT count(*) FROM {facts} WHERE 单号归一=?", (tracking,)).fetchone()[0]
            ambiguous = count != 1
    with core.ops() as db:
        db.execute("BEGIN")
        state = sync_state(db, "fees")
        alternate = db.execute("""SELECT * FROM fulfillment_fee_ledger WHERE source<>'winit' AND
            (order_no=? OR (order_no='' AND ?<>'' AND tracking=?)) ORDER BY charged_at DESC,id""",
                               (order_no, "" if ambiguous else tracking or "", tracking or "")).fetchall()
        if not winit_order:
            result = {"status": "not_applicable"}
        elif ambiguous:
            result = {"status": "ambiguous"}
        elif not state["syncedAt"]:
            result = {"status": "waiting" if configured() else "unconfigured"}
        else:
            result = fees_for_tracking(db, tracking) if tracking else {"status": "unmatched"}
        if any(item["source"] == "yunexpress" for item in alternate):
            first = db.execute("SELECT seen_at FROM fee_first_seen WHERE source='yunexpress' AND reference=?",
                               (tracking,)).fetchone()
            result["firstSeen"] = first[0] if first else None
        if result.get("firstSeen") and row[2]:
            shipped = datetime.fromisoformat(str(row[2])).replace(tzinfo=timezone(timedelta(hours=8)))
            result["delaySeconds"] = int(result["firstSeen"] - shipped.timestamp())
    if not alternate:
        return {**result, **state} if winit_order else result
    totals = defaultdict(Decimal, {key: Decimal(value) for key, value in result.get("totals", {}).items()})
    shipping = defaultdict(Decimal, {key: Decimal(value) for key, value in result.get("shipping", {}).items()})
    entries = list(result.get("rows", []))
    for fee in alternate:
        amount = Decimal(fee["amount"])
        totals[fee["currency"]] += amount
        if fee["charge"] == "last_mile":
            shipping[fee["currency"]] += amount
        entries.append({"source": fee["source"], "name": fee["name"], "amount": fee["amount"],
                        "currency": fee["currency"], "chargedAt": fee["charged_at"], "package": fee["package"],
                        "adjustment": bool(fee["adjustment"])})
    entries.sort(key=lambda entry: entry["chargedAt"], reverse=True)
    return {**result, "status": "billed", "rows": entries,
            "totals": {key: format(value, "f") for key, value in sorted(totals.items())},
            "shipping": {key: format(value, "f") for key, value in sorted(shipping.items())}}


@router.get("/inventory")
def inventory(request: Request, response: Response, mode: Literal["stock", "age"] = "stock",
              q: str = Query("", max_length=120), warehouse: str = Query("", max_length=2000),
              bucket: int | None = Query(None, ge=0, lt=len(AGE_BUCKETS)),
              page: int = Query(1, ge=1), size: int = Query(40, ge=1, le=100),
              start: date | None = None, end: date | None = None, days: Annotated[int, Query(ge=0, le=366)] = 0,
              currency: Annotated[str, Query(max_length=8)] = "",
              returns: Literal["", "Y", "N"] = ""):
    if not private_read(request, response):
        return {"status": "restricted"}
    table = "winit_stock" if mode == "stock" else "winit_age"
    with core.ops() as db:
        db.execute("BEGIN")
        state = sync_state(db, mode)
        if not state["syncedAt"]:
            return {"status": "waiting" if configured() else "unconfigured", **state}
        latest = db.execute("SELECT snapshot_day FROM winit_sync_state WHERE dataset=?", (mode,)).fetchone()[0]
        day = None
        range_args = []
        if latest:
            first, last = report_dates(date.fromisoformat(latest), start, end, days)
            range_args = [str(first), str(last)]
            terms, args = ["day BETWEEN ? AND ?"], range_args.copy()
            if mode == "age":
                inventory_filters(terms, args, mode, warehouse, "")
            date_table = "winit_age_daily" if mode == "age" else table
            day = latest if mode == "stock" and str(first) <= latest <= str(last) else db.execute(
                f"SELECT max(day) FROM {date_table} WHERE {' AND '.join(terms)}", args).fetchone()[0]
        if mode == "age":
            warehouses = [dict(row) for row in db.execute("""SELECT warehouse, max(warehouse_name) AS name,
                max(day) AS lastDate, coalesce(sum(row_count) FILTER (WHERE day=?),0) AS rows
                FROM winit_age_daily WHERE day BETWEEN ? AND ? GROUP BY warehouse ORDER BY warehouse""",
                                                          [day, *(range_args or [None, None])])]
            currencies = [row[0] for row in db.execute("""SELECT DISTINCT currency FROM winit_age_daily
                WHERE day BETWEEN ? AND ? AND currency<>'' ORDER BY 1""", range_args or [None, None])]
        else:
            warehouses = [dict(row) for row in db.execute(f"""SELECT warehouse, max(warehouse_name) AS name,count(*) AS rows
                FROM {table} WHERE day=? GROUP BY warehouse ORDER BY warehouse""", (latest,))]
            currencies = []
        terms, args = ["day=?"], [day]
        inventory_filters(terms, args, mode, warehouse, q, currency, returns)
        where = " AND ".join(terms)
        distribution = []
        if mode == "age":
            grouped = dict(db.execute(f"SELECT {AGE_BAND_SQL}, sum(units) FROM {table} WHERE {where} AND adjustment=0 GROUP BY 1", args))
            distribution = [grouped.get(index, 0) for index in range(len(AGE_BUCKETS))]
            if bucket is not None:
                lower, upper = AGE_BUCKETS[bucket]
                terms.extend(("adjustment=0", "age>=?"))
                args.append(lower)
                if upper is not None:
                    terms.append("age<=?")
                    args.append(upper)
            order = "age DESC, warehouse, sku, shelved, rowid"
        else:
            order = "onhand DESC, warehouse, sku, specification, returns"
        where = " AND ".join(terms)
        total = db.execute(f"SELECT count(*) FROM {table} WHERE {where}", args).fetchone()[0]
        page = min(page, max(1, (total + size - 1) // size))
        rows = [dict(row) for row in db.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                                               [*args, size, (page - 1) * size])]
        return {"status": "ready", "date": day, "rows": rows, "warehouses": warehouses, "currencies": currencies,
                "latestDate": latest, "distribution": distribution,
                "total": total, "page": page, "size": size, **state}


def report_dates(latest, start, end, days):
    first = start or (latest - timedelta(days=days - 1) if days else date.min)
    last = end or latest
    if start and end and first > last:
        raise HTTPException(422, "开始日期不能晚于结束日期")
    return first, last


def inventory_filters(terms, args, mode, warehouse, q, currency="", returns=""):
    codes = core.filter_values(warehouse)
    if codes:
        terms.append("warehouse IN (" + ",".join("?" for _ in codes) + ")")
        args.extend(codes)
    if q.strip():
        search = "sku || ' ' || name || ' ' || barcode" if mode == "age" else "sku || ' ' || name"
        terms.append(f"instr(lower({search}),lower(?))>0")
        args.append(q.strip())
    if mode == "age" and currency:
        terms.append("currency=?")
        args.append(currency)
    if mode == "stock" and returns:
        terms.append("returns=?")
        args.append(returns)
