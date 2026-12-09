"""Build only the approved site reports and SKU reference mapping; never copy ops.db."""
import argparse
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import os
import sqlite3

from openpyxl import load_workbook

from app.complaints import SCHEMA


def build(source, output):
    if output.exists() or output.suffix != '.sqlite3':
        raise ValueError('Use a new SQLite output file')
    with closing(sqlite3.connect((source/'ops.db').as_uri()+'?mode=ro',uri=True)) as src:
        src.execute('BEGIN')
        tables = (
            ('complaint_month','month,imported_at','',(),24),
            ('complaint_channel','month,channel,shipped,consultations,negative','',(),2000),
            ('complaint_tag','month,channel,tag,consultations','',(),10000),
            ('stock_snapshot','day,warehouse,warehouse_name,sku,name,specification,returns,onhand,available,pending,frozen,inbound',
             ' FROM winit_stock WHERE day=(SELECT max(day) FROM winit_stock)',(),25000),
            ('age_summary','day,warehouse,warehouse_name,band,currency,units',
             " FROM winit_age_daily WHERE regular_rows>0 AND day>=date((SELECT max(day) FROM winit_age_daily), '-365 day')",(),15000),
        )
        # Count in the source before copying. No order, fee, user, or credential tables are read.
        manifest = {}
        for table,fields,query,params,maximum in tables:
            query = query or ' FROM '+table
            n = src.execute('SELECT count(*)'+query,params).fetchone()[0]
            if not 0<n<=maximum:
                raise ValueError(f'{table}: missing data or outside import limit')
            manifest[table] = n
        pairs = defaultdict(set)
        with closing(load_workbook(source/'reference'/'sku-product-lines.xlsx',read_only=True,data_only=True)) as workbook:
            sheet = workbook['SKU品线清单']
            if not sheet.max_row or not 1<sheet.max_row<=60001:
                raise ValueError('SKU mapping outside import limit')
            it = sheet.values
            header = next(it)
            positions = [header.index(key) for key in ('所属平台','实发SKU','品线')]
            for i,row in enumerate(it,1):
                if i>60000: raise ValueError('SKU mapping outside import limit')
                values = [str(row[p]).strip() if row[p] is not None else '' for p in positions]
                if all(values):
                    if any(len(value)>120 for value in values): raise ValueError('SKU mapping value too long')
                    pairs[values[0].upper(),values[1].upper()].add(values[2])
        if not pairs:
            raise ValueError('Missing SKU mappings')
        fd = os.open(output,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        os.close(fd)
        try:
            with closing(sqlite3.connect(output)) as dst:
                dst.executescript(SCHEMA+'''
                  CREATE TABLE sku_line(platform TEXT,sku TEXT,line TEXT NOT NULL,PRIMARY KEY(platform,sku));
                  CREATE TABLE stock_snapshot(day TEXT,warehouse TEXT,warehouse_name TEXT,sku TEXT,name TEXT,
                    specification TEXT,returns TEXT,onhand INTEGER,available INTEGER,pending INTEGER,frozen INTEGER,inbound INTEGER,
                    PRIMARY KEY(day,warehouse,sku,specification,returns));
                  CREATE TABLE age_summary(day TEXT,warehouse TEXT,warehouse_name TEXT,band INTEGER,currency TEXT,units INTEGER,
                    PRIMARY KEY(day,warehouse,band,currency));
                ''')
                with dst:
                    for table,fields,query,params,maximum in tables:
                        query = query or ' FROM '+table
                        rows = src.execute('SELECT '+fields+query+' LIMIT ?',(*params,maximum+1)).fetchall()
                        if len(rows)!=manifest[table]: raise ValueError('Import row count mismatch')
                        dst.executemany(f'INSERT INTO {table} VALUES ({",".join("?" for _ in fields.split(","))})',rows)
                    dst.executemany('INSERT INTO sku_line VALUES(?,?,?)',((p,s,next(iter(v))) for (p,s),v in pairs.items() if len(v)==1))
                    assert dst.execute('PRAGMA quick_check').fetchone()[0]=='ok'
                    assert dst.execute('SELECT count(*) FROM sku_line').fetchone()[0]>0
        except Exception:
            output.unlink(missing_ok=True)
            raise
    print('Verified report rows:',manifest,'usable SKU mappings:',sum(len(v)==1 for v in pairs.values()),'conflicts excluded:',sum(len(v)>1 for v in pairs.values()))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('source',type=Path)
    p.add_argument('output',type=Path)
    args=p.parse_args()
    build(args.source.resolve(),args.output.resolve())
