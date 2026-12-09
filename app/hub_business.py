"""Read-only site reports from the approved, bounded business snapshot."""
from contextlib import closing, contextmanager
from datetime import date, timedelta
from functools import lru_cache
import sqlite3
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response

from . import complaints, core

router = APIRouter(prefix='/api')
ACCESS = {'complaints': {'admin', 'logistics', 'cs'}, 'inventory': {'admin', 'logistics'}}


def snapshot_path():
    return core.OPS_DB.with_name('hub-business.sqlite3')


@contextmanager
def snapshot():
    with closing(sqlite3.connect(snapshot_path().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        yield db


def eligible(user):
    return core.managed_hub_site() and not (user.get('preview') or user.get('openTest')) and snapshot_path().is_file()


def capabilities(user):
    if not eligible(user):
        return {}
    return {key: user['role'] in roles for key, roles in ACCESS.items()}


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


@router.get('/complaints')
def complaint_report(request: Request, response: Response, month: str = Query('', max_length=1000),
                     channel: str = Query('', max_length=2000), tag: str = Query('', max_length=120)):
    authorize(request, response, 'complaints')
    with snapshot() as db:
        return complaints.report(db, set(core.filter_values(month)), set(core.filter_values(channel)), tag)


@router.get('/hub-warehouse')
def warehouse_report(request: Request, response: Response, mode: Literal['stock','age'] = 'stock',
                     warehouse: str = Query('',max_length=100), q: str = Query('',max_length=100),
                     days: int = Query(90,ge=1,le=366), page: int = Query(1,ge=1,le=500),
                     size: int = Query(40,ge=1,le=100)):
    authorize(request, response, 'inventory')
    with snapshot() as db:
        if mode == 'stock':
            latest = db.execute('SELECT max(day) FROM stock_snapshot').fetchone()[0]
            warehouses = [dict(r) for r in db.execute('SELECT warehouse,max(warehouse_name) AS name FROM stock_snapshot WHERE day=? GROUP BY 1 ORDER BY 2', (latest,))]
            where, params = ['day=?'], [latest]
            if warehouse:
                where.append('warehouse=?'); params.append(warehouse)
            if q.strip():
                where.append("instr(lower(sku||' '||name),lower(?))>0"); params.append(q.strip())
            condition = ' AND '.join(where)
            total,onhand,available = db.execute(f'SELECT count(*),sum(onhand),sum(available) FROM stock_snapshot WHERE {condition}',params).fetchone()
            page = min(page,max(1,(total+size-1)//size))
            rows = [dict(r) for r in db.execute(f'''SELECT warehouse_name,sku,name,specification,returns,onhand,available,pending,frozen,inbound
                     FROM stock_snapshot WHERE {condition} ORDER BY onhand DESC,warehouse,sku,specification,returns LIMIT ? OFFSET ?''', [*params,size,(page-1)*size])]
            return dict(mode=mode,date=latest,total=total,onhand=onhand,available=available,rows=rows,warehouses=warehouses,page=page,size=size)
        latest = db.execute('SELECT max(day) FROM age_summary').fetchone()[0]
        warehouses = [dict(r) for r in db.execute('SELECT warehouse,max(warehouse_name) AS name FROM age_summary GROUP BY 1 ORDER BY 2')]
        if latest is None:
            return dict(mode=mode,date=None,rows=[],warehouses=warehouses)
        start = (date.fromisoformat(latest)-timedelta(days=days-1)).isoformat()
        rows = [dict(r) for r in db.execute('''SELECT day,band,currency,sum(units) AS units FROM age_summary
               WHERE day BETWEEN ? AND ? AND (?='' OR warehouse=?) GROUP BY day,band,currency ORDER BY day,band,currency LIMIT 15001''', (start,latest,warehouse,warehouse))]
        if len(rows)>15000:
            raise HTTPException(422,'请选择较短时间范围或指定仓库')
        return dict(mode=mode,date=latest,rows=rows,warehouses=warehouses)
