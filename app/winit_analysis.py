"""Financial and warehouse reports backed by locally synchronized WINIT records."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import Query, Request, Response

from . import core, winit
from .winit_sync import BEIJING


def money(value):
    return format(value, "f")


def date_bounds(oldest, latest, start, end, days):
    first, last = winit.report_dates(date.fromisoformat(latest), start, end, days)
    return max(date.fromisoformat(oldest), first), min(date.fromisoformat(latest), last)


def days_between(first, last):
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def period_bounds(day, period):
    if period == "week":
        first = day - timedelta(days=(day.weekday() + 1) % 7)
        return first, first + timedelta(days=6)
    if period == "month":
        first = day.replace(day=1)
        return first, (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return day, day


def period_series(first, last, amounts, covered, snapshots=None):
    today = datetime.now(BEIJING).date()
    reports = {}
    for period in ("day", "week", "month"):
        grouped = defaultdict(list)
        for day in days_between(first, last):
            grouped[period_bounds(day, period)].append(day)
        rows = []
        previous_amount = previous_units = None
        for (begin, end), dates in grouped.items():
            available = [day for day in dates if day in covered or day in amounts]
            total = sum((amounts.get(day, Decimal(0)) for day in available), Decimal(0)) if available else None
            full = dates[0] == begin and dates[-1] == end and end < today and all(day in covered for day in dates)
            delta = ((total - previous_amount) * 100 / abs(previous_amount)) if full and total is not None and previous_amount else None
            row = {"start": str(begin), "end": str(end), "observed": len(available),
                   "days": (end - begin).days + 1, "partial": not full,
                   "amount": money(total) if total is not None else None,
                   "change": round(float(delta), 2) if delta is not None else None}
            previous_amount = total if full else None
            if snapshots is not None:
                snapshot_day = next((day for day in reversed(dates) if day in snapshots), None)
                bands = snapshots[snapshot_day] if snapshot_day else None
                units = sum(bands) if bands is not None else None
                row.update(snapshotDay=str(snapshot_day) if snapshot_day else None, bands=bands, units=units,
                           unitsChange=units - previous_units if full and units is not None and previous_units is not None else None)
                previous_units = units if full else None
            rows.append(row)
        reports[period] = rows
    return reports


@winit.router.get("/fee-analysis")
def fees(request: Request, response: Response, start: date | None = None, end: date | None = None,
         days: int = Query(30, ge=0, le=366), currency: str = Query("", max_length=8),
         charge: str = Query("", max_length=1500), q: str = Query("", max_length=120),
         page: int = Query(1, ge=1), size: int = Query(40, ge=1, le=100), ledger_only: bool = False):
    if not winit.private_read(request, response):
        return {"status": "restricted"}
    with core.ops() as db:
        db.execute("BEGIN")
        state = winit.sync_state(db, "fees")
        oldest, latest = db.execute("SELECT min(charged_at),max(charged_at) FROM winit_fee WHERE charged_at<>''").fetchone() if state["syncedAt"] else (None, None)
        if not latest:
            return {"status": "waiting" if winit.configured() else "unconfigured", **state}
        first, last = date_bounds(oldest[:10], latest[:10], start, end, days)
        args = [str(first), str(last + timedelta(days=1))]
        terms = ["charged_at>=? AND charged_at<?"]
        currencies = [row[0] for row in db.execute("""
            SELECT currency FROM winit_fee WHERE charged_at>=? AND charged_at<?
            GROUP BY currency ORDER BY count(*) DESC,currency""", args)]
        if not currency and currencies:
            currency = currencies[0]
        if currency:
            terms.append("currency=?")
            args.append(currency)
        options = [dict(row) for row in db.execute(f"""SELECT charge,max(name) AS name,count(*) AS rows FROM winit_fee
            WHERE {' AND '.join(terms)} GROUP BY charge ORDER BY name,charge""", args)] if not ledger_only else []
        codes = core.filter_values(charge)
        if codes:
            terms.append("charge IN (" + ",".join("?" for _ in codes) + ")")
            args.extend(codes)
        if q.strip():
            terms.append("instr(lower(outbound || ' ' || tracking || ' ' || name),lower(?))>0")
            args.append(q.strip())
        where = " AND ".join(terms)
        order_count = "0" if ledger_only else "count(DISTINCT nullif(outbound,''))"
        total, orders = db.execute(f"SELECT count(*),{order_count} FROM winit_fee WHERE {where}", args).fetchone()
        page = min(page, max(1, (total + size - 1) // size))
        rows = [dict(row) for row in db.execute(f"""SELECT outbound,package,tracking,name,charge,amount,currency,charged_at,adjustment
            FROM winit_fee WHERE {where} ORDER BY charged_at DESC,id LIMIT ? OFFSET ?""", [*args, size, (page - 1) * size])]
        if ledger_only:
            return {"status": "ready", "rows": rows, "page": page, "total": total, **state}
        amounts, by_charge = defaultdict(Decimal), defaultdict(Decimal)
        charge_names = {row["charge"]: row["name"] for row in options}
        shipping = Decimal(0)
        for day, code, value, count in db.execute(f"""SELECT substr(charged_at,1,10),charge,amount,count(*)
                FROM winit_fee WHERE {where} GROUP BY 1,2,3""", args):
            net = Decimal(value) * count
            amounts[date.fromisoformat(day)] += net
            by_charge[code] += net
            if code in winit.LAST_MILE_CHARGES:
                shipping += net
        known = {date.fromisoformat(row[0]) for row in db.execute("""SELECT day FROM winit_sync_day
            WHERE dataset='fees' AND rows IS NOT NULL AND day BETWEEN ? AND ?""", (str(first), str(last)))}
    net = sum(amounts.values(), Decimal(0))
    breakdown = [{"code": code, "name": charge_names.get(code) or code, "amount": money(value)}
                 for code, value in sorted(by_charge.items(), key=lambda item: (-abs(item[1]), item[0]))]
    return {"status": "ready", "start": str(first), "end": str(last), "currency": currency, "currencies": currencies,
            "charges": options, "breakdown": breakdown, "schedule": period_series(first, last, amounts, known),
            "net": money(net), "shipping": money(shipping), "orders": orders,
            "average": money(net / orders) if orders else None, "rows": rows, "page": page, "total": total, **state}


@winit.router.get("/age-analysis")
def age(request: Request, response: Response, start: date | None = None, end: date | None = None,
        days: int = Query(90, ge=0, le=366), warehouse: str = Query("", max_length=2000),
        q: str = Query("", max_length=120), currency: str = Query("", max_length=8),
        bucket: int | None = Query(None, ge=0, lt=len(winit.AGE_BUCKETS))):
    if not winit.private_read(request, response):
        return {"status": "restricted"}
    with core.ops() as db:
        db.execute("BEGIN")
        state = winit.sync_state(db, "age")
        oldest, latest = db.execute("SELECT min(day),max(day) FROM winit_age").fetchone() if state["syncedAt"] else (None, None)
        if not latest:
            return {"status": "waiting" if winit.configured() else "unconfigured"}
        first, last = date_bounds(oldest, latest, start, end, days)
        terms, args = ["day BETWEEN ? AND ?", "adjustment=0"], [str(first), str(last)]
        snapshots = {date.fromisoformat(row[0]): [0] * len(winit.AGE_BUCKETS)
                     for row in db.execute("SELECT DISTINCT day FROM winit_age WHERE day BETWEEN ? AND ?", args)}
        winit.inventory_filters(terms, args, "age", warehouse, q)
        if bucket is not None:
            lower, upper = winit.AGE_BUCKETS[bucket]
            terms.append("age>=?")
            args.append(lower)
            if upper is not None:
                terms.append("age<=?")
                args.append(upper)
        where = " AND ".join(terms)
        age_band = "CASE WHEN age<=30 THEN 0 WHEN age<=60 THEN 1 WHEN age<=90 THEN 2 WHEN age<=180 THEN 3 ELSE 4 END"
        for day, band, units in db.execute(f"SELECT day,{age_band},sum(units) FROM winit_age WHERE {where} GROUP BY 1,2", args):
            snapshots[date.fromisoformat(day)][band] = units
        if not currency:
            row = db.execute(f"""SELECT currency FROM winit_age WHERE {where} AND currency<>''
                GROUP BY currency ORDER BY count(*) DESC,currency LIMIT 1""", args).fetchone()
            currency = row[0] if row else ""
        amounts = defaultdict(Decimal)
        for day, value, count in db.execute(f"""SELECT day,amount,count(*) FROM winit_age
                WHERE {where} AND currency=? GROUP BY 1,2""", [*args, currency]):
            amounts[date.fromisoformat(day)] += Decimal(value) * count
    return {"status": "ready", "start": str(first), "end": str(last), "currency": currency,
            "schedule": period_series(first, last, amounts, set(snapshots), snapshots)}
