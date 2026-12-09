"""Read-only site reports from the approved, bounded business snapshot."""
from contextlib import closing, contextmanager
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response

from . import complaints, core

router = APIRouter(prefix='/api')
ACCESS = {
    'complaints': {'admin', 'logistics', 'cs'},
    'inventory': {'admin', 'logistics'},
    'fees': {'admin', 'logistics'},
}
REQUIRED_TABLES = {
    'complaints': ('complaint_month', 'complaint_channel', 'complaint_tag'),
    'inventory': ('stock_snapshot', 'age_summary'),
    'fees': ('fee_daily_summary', 'fee_charge_daily'),
}
SOURCE_LABELS = {
    'winit': '万邑通',
    'yunexpress': '云途',
    '3PE': '3PE',
}


def snapshot_path():
    return core.OPS_DB.with_name('hub-business.sqlite3')


@contextmanager
def snapshot():
    with closing(sqlite3.connect(snapshot_path().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        yield db


def eligible(user):
    return core.managed_hub_site() and not (user.get('preview') or user.get('openTest')) and snapshot_path().is_file()


def _snapshot_tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def _dataset_meta(db, dataset):
    if 'snapshot_meta' not in _snapshot_tables(db):
        return {}
    row = db.execute(
        'SELECT latest_date, synced_at, row_count FROM snapshot_meta WHERE dataset=?', (dataset,)
    ).fetchone()
    return dict(row) if row else {}


def capabilities(user):
    if not eligible(user):
        return {}
    try:
        with snapshot() as db:
            tables = _snapshot_tables(db)
    except sqlite3.Error:
        return {}
    return {
        key: (user['role'] in roles and set(REQUIRED_TABLES[key]).issubset(tables))
        for key, roles in ACCESS.items()
    }


def authorize(request, response, key):
    user = core.require_user(request)
    if not eligible(user) or user['role'] not in ACCESS[key]:
        raise HTTPException(403, '当前账号无此报表访问权限，或数据尚未接入')
    response.headers['Cache-Control'] = 'private, no-store'


def mapping_version():
    if not core.managed_hub_site():
        return None
    p = snapshot_path()
    try:
        s = p.stat()
    except FileNotFoundError:
        return None
    return str(p), s.st_ino, s.st_size, s.st_mtime_ns


@lru_cache(maxsize=2)
def mapping(version):
    if version is None:
        return {}
    with snapshot() as db:
        rows = db.execute('SELECT platform,sku,line FROM sku_line LIMIT 60001').fetchall()
    if len(rows) > 60000:
        raise HTTPException(503, '品线映射超出本站允许范围')
    by_line = {}
    for platform, sku, line in rows:
        by_line.setdefault(line, []).append((platform, sku))
    return by_line


def product_join(version, line):
    if not line:
        return '', []
    pairs = mapping(version).get(line)
    if pairs is None:
        raise HTTPException(422, '请选择可用的 SKU 品线')
    platforms, skus = map(list, zip(*pairs))
    return '''SEMI JOIN (SELECT unnest(?::VARCHAR[]) AS platform, unnest(?::VARCHAR[]) AS sku) pl
              ON pl.platform=upper(trim(o.平台)) AND pl.sku=upper(trim(s.sku))''', [platforms, skus]


def _money(value: Decimal) -> str:
    return format(value.quantize(Decimal('0.01')), 'f')


def _bucket_key(day_str: str, period: str) -> str:
    if period == 'month':
        return day_str[:7]
    if period == 'week':
        d = date.fromisoformat(day_str)
        sunday = d - timedelta(days=(d.weekday() + 1) % 7)
        return sunday.isoformat()
    return day_str


@router.get('/complaints')
def complaint_report(request: Request, response: Response, month: str = Query('', max_length=1000),
                     channel: str = Query('', max_length=2000), tag: str = Query('', max_length=120)):
    authorize(request, response, 'complaints')
    with snapshot() as db:
        return complaints.report(db, set(core.filter_values(month)), set(core.filter_values(channel)), tag)


@router.get('/hub-warehouse')
def warehouse_report(request: Request, response: Response, mode: Literal['stock', 'age'] = 'stock',
                     warehouse: str = Query('', max_length=100), q: str = Query('', max_length=100),
                     days: int = Query(90, ge=1, le=366), page: int = Query(1, ge=1, le=500),
                     size: int = Query(40, ge=1, le=100)):
    authorize(request, response, 'inventory')
    with snapshot() as db:
        meta = _dataset_meta(db, mode)
        if mode == 'stock':
            latest = db.execute('SELECT max(day) FROM stock_snapshot').fetchone()[0]
            warehouses = [dict(r) for r in db.execute(
                'SELECT warehouse,max(warehouse_name) AS name FROM stock_snapshot WHERE day=? GROUP BY 1 ORDER BY 2',
                (latest,),
            )]
            where, params = ['day=?'], [latest]
            if warehouse:
                where.append('warehouse=?')
                params.append(warehouse)
            if q.strip():
                where.append("instr(lower(sku||' '||name),lower(?))>0")
                params.append(q.strip())
            condition = ' AND '.join(where)
            total, onhand, available = db.execute(
                f'SELECT count(*),sum(onhand),sum(available) FROM stock_snapshot WHERE {condition}', params
            ).fetchone()
            page = min(page, max(1, (total + size - 1) // size))
            rows = [dict(r) for r in db.execute(
                f'''SELECT warehouse_name,sku,name,specification,returns,onhand,available,pending,frozen,inbound
                    FROM stock_snapshot WHERE {condition}
                    ORDER BY onhand DESC,warehouse,sku,specification,returns LIMIT ? OFFSET ?''',
                [*params, size, (page - 1) * size],
            )]
            return dict(
                mode=mode, date=latest, syncedAt=meta.get('synced_at'),
                total=total, onhand=onhand, available=available, rows=rows,
                warehouses=warehouses, page=page, size=size,
            )
        latest = db.execute('SELECT max(day) FROM age_summary').fetchone()[0]
        warehouses = [dict(r) for r in db.execute(
            'SELECT warehouse,max(warehouse_name) AS name FROM age_summary GROUP BY 1 ORDER BY 2'
        )]
        if latest is None:
            return dict(mode=mode, date=None, syncedAt=meta.get('synced_at'), rows=[], warehouses=warehouses)
        start = (date.fromisoformat(latest) - timedelta(days=days - 1)).isoformat()
        rows = [dict(r) for r in db.execute(
            '''SELECT day,band,currency,sum(units) AS units FROM age_summary
               WHERE day BETWEEN ? AND ? AND (?='' OR warehouse=?)
               GROUP BY day,band,currency ORDER BY day,band,currency LIMIT 15001''',
            (start, latest, warehouse, warehouse),
        )]
        if len(rows) > 15000:
            raise HTTPException(422, '请选择较短时间范围或指定仓库')
        return dict(mode=mode, date=latest, syncedAt=meta.get('synced_at'), rows=rows, warehouses=warehouses)


@router.get('/hub-fees')
def fee_summary_report(
    request: Request,
    response: Response,
    source: Literal['', 'winit', 'yunexpress', '3PE'] = '',
    currency: str = Query('', max_length=8),
    days: int = Query(90, ge=0, le=366),
    include_adjustments: bool = True,
    period: Literal['day', 'week', 'month'] = 'month',
):
    authorize(request, response, 'fees')
    with snapshot() as db:
        if not set(REQUIRED_TABLES['fees']).issubset(_snapshot_tables(db)):
            raise HTTPException(503, '费用汇总快照尚未同步')
        meta = _dataset_meta(db, 'fees')
        sources = [
            {'value': row[0], 'label': SOURCE_LABELS.get(row[0], row[0])}
            for row in db.execute('SELECT DISTINCT source FROM fee_daily_summary ORDER BY source')
        ]
        currencies = [
            row[0] for row in db.execute('SELECT DISTINCT currency FROM fee_daily_summary ORDER BY currency')
        ]
        latest = db.execute(
            "SELECT max(day) FROM fee_daily_summary WHERE (?='' OR source=?) AND (?='' OR currency=?)",
            (source, source, currency.upper(), currency.upper()),
        ).fetchone()[0]
        if latest is None:
            return {
                'syncedAt': meta.get('synced_at'), 'latestDate': None, 'startDate': None, 'endDate': None,
                'sources': sources, 'currencies': currencies, 'totalsByCurrency': [],
                'bySource': [], 'trend': {'period': period, 'buckets': [], 'series': []}, 'charges': [],
            }
        start_bound = (date.fromisoformat(latest) - timedelta(days=days - 1)).isoformat() if days else '0000-01-01'
        curr_filter = currency.strip().upper()
        where = ['day BETWEEN ? AND ?']
        params: list = [start_bound, latest]
        if source:
            where.append('source=?')
            params.append(source)
        if curr_filter:
            where.append('currency=?')
            params.append(curr_filter)
        if not include_adjustments:
            where.append('adjustment=0')
        clause = ' AND '.join(where)

        daily_rows = db.execute(
            f'SELECT source, day, currency, adjustment, rows, billed, amount FROM fee_daily_summary WHERE {clause} ORDER BY day, source, currency',
            params,
        ).fetchall()
        charge_rows = db.execute(
            f'SELECT source, day, charge, name, currency, adjustment, rows, billed, amount FROM fee_charge_daily WHERE {clause} ORDER BY source, charge, currency, day',
            params,
        ).fetchall()

    totals_by_curr: dict[str, dict] = {}
    by_source: dict[tuple[str, str], dict] = {}
    trend_buckets: set[str] = set()
    trend_values: dict[tuple[str, str], dict[str, Decimal]] = {}
    actual_start = None
    actual_end = None

    for row in daily_rows:
        src, day_str, curr, adj, cnt, billed = row['source'], row['day'], row['currency'], int(row['adjustment']), int(row['rows']), int(row['billed'])
        amt = Decimal(row['amount'])
        if actual_start is None or day_str < actual_start:
            actual_start = day_str
        if actual_end is None or day_str > actual_end:
            actual_end = day_str

        t_curr = totals_by_curr.setdefault(curr, {
            'currency': curr, 'amount': Decimal(0), 'regularAmount': Decimal(0),
            'adjustmentAmount': Decimal(0), 'rows': 0, 'billed': 0,
        })
        t_curr['amount'] += amt
        if adj:
            t_curr['adjustmentAmount'] += amt
        else:
            t_curr['regularAmount'] += amt
        t_curr['rows'] += cnt
        t_curr['billed'] += billed

        s_entry = by_source.setdefault((src, curr), {
            'source': src, 'label': SOURCE_LABELS.get(src, src), 'currency': curr,
            'startDate': day_str, 'endDate': day_str, 'amount': Decimal(0),
            'regularAmount': Decimal(0), 'adjustmentAmount': Decimal(0), 'rows': 0, 'billed': 0,
        })
        if day_str < s_entry['startDate']:
            s_entry['startDate'] = day_str
        if day_str > s_entry['endDate']:
            s_entry['endDate'] = day_str
        s_entry['amount'] += amt
        if adj:
            s_entry['adjustmentAmount'] += amt
        else:
            s_entry['regularAmount'] += amt
        s_entry['rows'] += cnt
        s_entry['billed'] += billed

        bucket = _bucket_key(day_str, period)
        trend_buckets.add(bucket)
        b_map = trend_values.setdefault((src, curr), {})
        b_map[bucket] = b_map.get(bucket, Decimal(0)) + amt

    charge_totals: dict[tuple[str, str, str], dict] = {}
    for row in charge_rows:
        src, charge_code, name, curr, adj = row['source'], row['charge'], row['name'], row['currency'], int(row['adjustment'])
        cnt, billed, amt = int(row['rows']), int(row['billed']), Decimal(row['amount'])
        entry = charge_totals.setdefault((src, charge_code, curr), {
            'source': src, 'label': SOURCE_LABELS.get(src, src), 'charge': charge_code, 'name': name,
            'currency': curr, 'amount': Decimal(0), 'regularAmount': Decimal(0),
            'adjustmentAmount': Decimal(0), 'rows': 0, 'billed': 0,
        })
        if name:
            entry['name'] = name
        entry['amount'] += amt
        if adj:
            entry['adjustmentAmount'] += amt
        else:
            entry['regularAmount'] += amt
        entry['rows'] += cnt
        entry['billed'] += billed

    ordered_buckets = sorted(trend_buckets)
    trend_series = [
        {
            'source': src,
            'label': SOURCE_LABELS.get(src, src),
            'currency': curr,
            'values': [float(b_map.get(bucket, Decimal(0)).quantize(Decimal('0.01'))) for bucket in ordered_buckets],
        }
        for (src, curr), b_map in sorted(trend_values.items())
    ]

    def serialize_money(item):
        return {
            **item,
            'amount': _money(item['amount']),
            'regularAmount': _money(item['regularAmount']),
            'adjustmentAmount': _money(item['adjustmentAmount']),
        }

    ordered_charges = sorted(charge_totals.values(), key=lambda x: (-abs(x['amount']), x['source'], x['charge']))[:200]
    ordered_sources = sorted(by_source.values(), key=lambda x: (x['currency'], -abs(x['amount']), x['source']))
    ordered_currencies = sorted(totals_by_curr.values(), key=lambda x: x['currency'])

    return {
        'syncedAt': meta.get('synced_at'),
        'latestDate': latest,
        'startDate': actual_start,
        'endDate': actual_end,
        'sources': sources,
        'currencies': currencies,
        'totalsByCurrency': [serialize_money(x) for x in ordered_currencies],
        'bySource': [serialize_money(x) for x in ordered_sources],
        'trend': {'period': period, 'buckets': ordered_buckets, 'series': trend_series},
        'charges': [serialize_money(x) for x in ordered_charges],
    }
