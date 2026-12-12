"""Validate and merge site 11's approved carrier history package during maintenance."""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal
from itertools import groupby, islice
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
import hashlib
import json
import os
import re
import shutil
import sqlite3

import duckdb

from . import datapaths


BASELINE_SHA = "bf7dcf563899f15db5a0ded9da3645f69dbb57f9d061334f4d8014334ea974db"
MAX_UPLOAD = 512 * 1024**2
RECEIPT = "site_carrier_history_receipt"
FIELDS = {
    "winit_fee": "id outbound package tracking charge name amount currency charged_at adjustment",
    "fulfillment_fee_ledger": "source id order_no outbound package tracking charge name amount currency charged_at adjustment",
    "winit_package": "outbound package tracking",
    "winit_stock": "day warehouse warehouse_name sku name specification returns onhand available pending frozen inbound doi",
    "winit_age": "day warehouse warehouse_name sku name barcode shelved age units amount currency adjustment",
    "winit_age_daily": "day warehouse warehouse_name band currency row_count regular_rows units amount",
    "winit_sync_state": "dataset synced_at snapshot_day",
    "trk_event": "单号 事件时间 主状态 子状态 描述 地点 是否签收 入库时间 运输商代码 事件承运商代码 事件承运商 事件键 原始顺序 当地时间",
    "trk_status": "单号 carrier 状态 状态中文 子状态 最新事件时间 最新描述 地点 是否签收 签收时间 运输天数 下单后天数 停滞天数 EDD起 EDD止 风险因子 查询时间 最新事件当地时间 签收当地时间",
    "trk_milestone": "单号 节点 时间 当地时间",
    "trk_missing": "单号 carrier 首次发现 末次检查 检查次数",
    "trk_archive_event": "tracking_no carrier_code provider_position event_position provider_code provider_name event_time_utc event_time_raw event_time_iso stage substatus description location",
    "trk_archive_summary": "单号 履约单号 回补状态 carrier 事件数 状态 状态中文 子状态 最新事件时间 最新描述 地点 签收时间 查询时间 是否签收",
}
KEYS = {
    "winit_fee": "id", "fulfillment_fee_ledger": "source id", "winit_package": "outbound package tracking",
    "winit_stock": "day warehouse sku specification returns", "winit_age_daily": "day warehouse band currency",
    "winit_sync_state": "dataset", "trk_event": "单号 运输商代码 事件键", "trk_status": "单号",
    "trk_milestone": "单号 节点", "trk_missing": "单号",
    "trk_archive_event": "tracking_no carrier_code provider_position event_position", "trk_archive_summary": "单号 履约单号",
}
FEES = ("winit_fee", "fulfillment_fee_ledger")


class ImportConflict(ValueError):
    pass


def approved_sha():
    value = os.environ.get("OPS_CARRIER_HISTORY_SHA256", BASELINE_SHA).lower()
    if not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("Invalid approved carrier history hash")
    return value


def digest(stream):
    result = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        result.update(block)
    return result.hexdigest()


def fields(names, alias=""):
    return ",".join(f'{alias}"{c}"' for c in names)


def equal(keys, op="IS NOT DISTINCT FROM"):
    return " AND ".join(f't."{k}" {op} s."{k}"' for k in keys)


def prepare(con, archive, directory, expected_sha):
    with archive.open("rb") as stream:
        if digest(stream) != expected_sha:
            raise ValueError("Carrier bundle SHA-256 mismatch")
        stream.seek(0)
        with ZipFile(stream) as z:
            entries = z.infolist()
            if len(entries) > 4096 or len(entries) != len(set(z.namelist())) or sum(i.file_size for i in entries) > 2 * 1024**3:
                raise ValueError("Invalid carrier bundle size or duplicate members")
            if z.getinfo("manifest.json").file_size > 2 * 1024**2:
                raise ValueError("Oversize manifest")
            manifest = json.loads(z.read("manifest.json"))
            datasets = manifest["datasets"]
            if manifest["format"] != 1 or manifest["site"] != 11 or not datasets or not set(datasets) <= FIELDS.keys():
                raise ValueError("Unexpected site or datasets")
            seen = {"manifest.json"}
            if "local-reconciliation.json" in z.namelist():
                seen.add("local-reconciliation.json")
            for name, spec in datasets.items():
                parts = []
                recorded = 0
                for idx, part in enumerate(spec["parts"]):
                    member = part["file"]
                    if not re.fullmatch(name + r"/(?:batch_id=[0-9]+/data_[0-9]+|[0-9]{4,})\.parquet", member) or member in seen:
                        raise ValueError(f"Invalid part in {name}")
                    seen.add(member)
                    if z.getinfo(member).file_size != part["bytes"] or not 0 <= part["rows"] <= 60000:
                        raise ValueError(f"Invalid part metadata in {name}")
                    path = directory / f"{name}-{idx}.parquet"
                    with z.open(member) as src, path.open("xb") as out:
                        shutil.copyfileobj(src, out)
                    with path.open("rb") as src:
                        if digest(src) != part["sha256"]:
                            raise ValueError(f"Part hash mismatch in {name}")
                    n = con.execute("SELECT count(*) FROM read_parquet(?,hive_partitioning=false)", [str(path)]).fetchone()[0]
                    if n != part["rows"]:
                        raise ValueError(f"Part count mismatch in {name}")
                    recorded += n
                    parts.append(str(path))
                if recorded != spec["exported_rows"] or recorded != spec["source_rows"]:
                    raise ValueError(f"Incomplete dataset: {name}")
                if not parts:
                    continue
                cols = fields(FIELDS[name].split())
                con.execute(f"CREATE TEMP TABLE src_{name} AS SELECT {cols} FROM read_parquet(?,hive_partitioning=false)", [parts])
                if name in KEYS:
                    keys = fields(KEYS[name].split())
                    duplicates = con.execute(f"SELECT 1 FROM src_{name} GROUP BY {keys} HAVING count(*)>1 LIMIT 1").fetchone()
                    if duplicates:
                        raise ValueError(f"Duplicate input key: {name}")
            if set(z.namelist()) != seen:
                raise ValueError("Unexpected carrier bundle member")
    active = {name for name, spec in datasets.items() if spec["parts"]}
    if "fulfillment_fee_ledger" in active and con.execute("SELECT 1 FROM src_fulfillment_fee_ledger WHERE source IS DISTINCT FROM 'yunexpress' LIMIT 1").fetchone():
        raise ValueError("Unexpected fee origin")
    if "winit_sync_state" in active and con.execute("SELECT 1 FROM src_winit_sync_state WHERE dataset NOT IN ('age','fees','stock','outbounds') LIMIT 1").fetchone():
        raise ValueError("Unexpected sync dataset")
    expected = {(r["table"], r["month"], r["currency"]): Decimal(r["net"]) for r in manifest["fee_reconciliation"]}
    totals = {}
    for name in FEES:
        if name not in active:
            continue
        for month, currency, amount in con.execute(f"SELECT substr(charged_at,1,7),currency,sum(amount::DECIMAL(38,12)) FROM src_{name} GROUP BY 1,2").fetchall():
            totals[name, month, currency] = amount
    if totals != expected:
        raise ValueError("Fee reconciliation failed")
    return active, manifest["fee_reconciliation"]


def merge_keyed_sqlite(db, con, name):
    cols = FIELDS[name].split()
    keys = KEYS[name].split()
    layout = db.execute(f"PRAGMA table_info({name})").fetchall()
    if [r[1] for r in sorted(layout, key=lambda r: r[5]) if r[5]] != keys:
        raise ValueError(f"Unexpected site primary key: {name}")
    fieldlist = fields(cols)
    join = equal(keys, "IS")
    changes = " OR ".join(f't."{c}" IS NOT s."{c}"' for c in cols if c not in keys)
    db.execute(f"CREATE TEMP TABLE batch AS SELECT {fieldlist} FROM {name} WHERE 0")
    cursor = con.execute(f"SELECT {fieldlist} FROM src_{name}")
    added = updated = matched = 0
    while batch := cursor.fetchmany(20000):
        db.executemany("INSERT INTO batch VALUES(" + ",".join("?" for _ in cols) + ")", batch)
        if name == "winit_sync_state":
            updated += db.execute("""
                UPDATE winit_sync_state AS t SET synced_at=s.synced_at,snapshot_day=coalesce(s.snapshot_day,t.snapshot_day)
                FROM batch AS s WHERE s.dataset=t.dataset AND julianday(s.synced_at)>coalesce(julianday(t.synced_at),0)
                AND (s.snapshot_day IS NULL OR t.snapshot_day IS NULL OR s.snapshot_day>=t.snapshot_day)
            """).rowcount
        elif changes and db.execute(f"SELECT 1 FROM batch s JOIN {name} t ON {join} WHERE {changes} LIMIT 1").fetchone():
            raise ImportConflict(f"{name}: existing row differs for the same business key")
        added_now = db.execute(f"INSERT INTO {name} ({fieldlist}) SELECT {fieldlist} FROM batch s WHERE NOT EXISTS (SELECT 1 FROM {name} t WHERE {join})").rowcount
        added += added_now
        matched += len(batch) - added_now
        predicate = f" WHERE NOT ({changes})" if changes and name != "winit_sync_state" else ""
        if db.execute(f"SELECT count(*) FROM batch s JOIN {name} t ON {join}{predicate}").fetchone()[0] != len(batch):
            raise ValueError(f"Site row verification failed: {name}")
        db.execute("DELETE FROM batch")
    db.execute("DROP TABLE batch")
    return {"inserted": added, "updated": updated, "retained": matched - updated}


def rows(cursor):
    while part := cursor.fetchmany(15000):
        yield from part


def merge_age(db, con):
    cols = FIELDS["winit_age"].split()
    fs = fields(cols)
    db.execute(f"CREATE TEMP TABLE age_input AS SELECT {fs} FROM winit_age WHERE 0")
    cursor = con.execute(f"SELECT {fs} FROM src_winit_age ORDER BY day,warehouse")
    added = retained = 0
    for scope, group in groupby(rows(cursor), key=lambda row: row[:2]):
        for batch in iter(lambda: list(islice(group, 15000)), []):
            db.executemany("INSERT INTO age_input VALUES(" + ",".join("?" for _ in cols) + ")", batch)
        old = db.execute("SELECT count(*) FROM winit_age WHERE day=? AND warehouse=?", scope).fetchone()[0]
        total = db.execute("SELECT count(*) FROM age_input").fetchone()[0]
        if old:
            previous = f"SELECT {fs},count(*) AS n FROM winit_age WHERE day=? AND warehouse=? GROUP BY {fs}"
            incoming = f"SELECT {fs},count(*) AS n FROM age_input GROUP BY {fs}"
            if db.execute(f"SELECT 1 FROM ({previous}) t LEFT JOIN ({incoming}) s USING ({fs}) WHERE s.n IS NULL OR t.n>s.n LIMIT 1", scope).fetchone():
                raise ImportConflict("winit_age: site snapshot contains different rows for an overlapping date and warehouse")
            if old < total:
                db.execute(f"""INSERT INTO winit_age ({fs}) SELECT {fields(cols, 's.')} FROM
                    (SELECT *,row_number() OVER (PARTITION BY {fs}) AS seq FROM age_input) s
                    LEFT JOIN ({previous}) t USING ({fs}) WHERE s.seq>coalesce(t.n,0)""", scope)
        else:
            db.execute(f"INSERT INTO winit_age ({fs}) SELECT {fs} FROM age_input")
        if db.execute("SELECT count(*) FROM winit_age WHERE day=? AND warehouse=?", scope).fetchone()[0] != total:
            raise ValueError("Site age snapshot verification failed")
        added += total - old
        retained += old
        db.execute("DELETE FROM age_input")
    db.execute("DROP TABLE age_input")
    return {"inserted": added, "retained": retained}


def merge_tracking(con, name):
    cols = FIELDS[name].split()
    keys = KEYS[name].split()
    fs = fields(cols)
    join = equal(keys)
    source = f"src_{name}"
    exists = con.execute("SELECT 1 FROM information_schema.tables WHERE table_catalog=current_database() AND table_schema='main' AND table_name=?", [name]).fetchone()
    if not exists:
        con.execute(f"CREATE TABLE {name} AS SELECT {fs} FROM {source} LIMIT 0")
        if name in ("trk_status", "trk_milestone", "trk_missing"):
            con.execute(f"ALTER TABLE {name} ADD PRIMARY KEY ({fields(keys)})")
        if name == "trk_archive_event":
            con.execute("CREATE INDEX ix_trk_archive_event_number ON trk_archive_event(tracking_no)")
    existing = {row[0] for row in con.execute(f"DESCRIBE {name}").fetchall()}
    optional = {"运输商代码": "INTEGER", "事件承运商代码": "INTEGER", "事件承运商": "VARCHAR",
                "事件键": "VARCHAR", "原始顺序": "INTEGER", "当地时间": "VARCHAR",
                "最新事件当地时间": "VARCHAR", "签收当地时间": "VARCHAR"}
    for col in cols:
        if col not in existing:
            if col not in optional:
                raise ValueError(f"Unexpected site schema: {name}")
            con.execute(f'ALTER TABLE {name} ADD COLUMN "{col}" {optional[col]}')
    extra = ""
    newer = None
    if name in ("trk_status", "trk_archive_summary"):
        newer = """s.查询时间 IS NOT NULL AND (t.查询时间 IS NULL OR s.查询时间>t.查询时间)
                   AND NOT (t.是否签收 IS TRUE AND s.是否签收 IS DISTINCT FROM TRUE)"""
    elif name == "trk_event":
        legacy = equal("单号 事件时间 主状态 子状态 描述 地点".split())
        legacy += " AND (t.运输商代码 IS NULL OR t.运输商代码 IS NOT DISTINCT FROM s.运输商代码)"
        legacy += " AND (nullif(t.事件承运商,'') IS NULL OR t.事件承运商 IS NOT DISTINCT FROM s.事件承运商)"
        if con.execute(f"""SELECT 1 FROM trk_event t JOIN {source} s ON {legacy}
                WHERE nullif(t.事件键,'') IS NULL GROUP BY t.rowid HAVING count(*)>1 LIMIT 1""").fetchone():
            raise ImportConflict("trk_event: an older event matches multiple source events")
        extra = f"AND NOT EXISTS (SELECT 1 FROM trk_event t WHERE nullif(t.事件键,'') IS NULL AND {legacy})"
    elif name == "trk_milestone":
        # An existing milestone may have been corrected on the site since the export.
        newer = "s.时间=t.时间 AND t.当地时间 IS NULL AND s.当地时间 IS NOT NULL"
    elif name == "trk_missing":
        source = "(SELECT s.* FROM src_trk_missing s ANTI JOIN trk_status USING (单号))"
        newer = "s.末次检查>t.末次检查 AND s.检查次数>=t.检查次数"
    elif name == "trk_archive_event":
        compare = equal([c for c in cols if c not in keys])
        if con.execute(f"SELECT 1 FROM {source} s JOIN {name} t ON {join} WHERE NOT ({compare}) LIMIT 1").fetchone():
            raise ImportConflict("trk_archive_event: overlapping archive positions have different event details")
    updated = 0
    if newer:
        assignments = ",".join(f'"{c}"=s."{c}"' for c in cols if c not in keys)
        if name == "trk_missing":
            assignments = 'carrier=s.carrier, 末次检查=s.末次检查, 检查次数=s.检查次数, 首次发现=least(t.首次发现,s.首次发现)'
        updated = con.execute(f"UPDATE {name} t SET {assignments} FROM {source} s WHERE {join} AND {newer}").fetchone()[0]
    inserted = con.execute(f"""INSERT INTO {name} ({fs}) SELECT {fields(cols, 's.')} FROM {source} s
        WHERE NOT EXISTS (SELECT 1 FROM {name} t WHERE {join}) {extra}""").fetchone()[0]
    result = {"inserted": inserted, "updated": updated}
    return result


def database_receipt(db, sha):
    db.execute(f"CREATE TABLE IF NOT EXISTS {RECEIPT} (sha VARCHAR PRIMARY KEY, result VARCHAR NOT NULL)")
    record = db.execute(f"SELECT result FROM {RECEIPT} WHERE sha=?", [sha]).fetchone()
    return json.loads(record[0]) if record else None


def refresh_reports(con, ops):
    from . import analytics_snapshot, rules, track_lookup
    import alerts
    track_lookup.build(con)
    analytics_snapshot.build(con)
    hits, _ = alerts.calculate(con, None, *rules.load_settings(ops))
    if con.execute("SELECT 1 FROM computed_alerts GROUP BY 履约单号,规则 HAVING count(*)>1 LIMIT 1").fetchone():
        raise ValueError("Duplicate business alerts after tracking merge")
    con.execute("CREATE OR REPLACE TABLE fct_alert AS SELECT * FROM computed_alerts")
    alerts.write_order_alert(con)
    if con.execute("SELECT count(*) FROM fct_alert").fetchone()[0] != hits:
        raise ValueError("Business alert count mismatch")


def apply(archive, sha):
    from . import core
    import alerts
    if not core.managed_hub_site() or not core.DUCK_DB.is_file() or not core.OPS_DB.is_file():
        raise RuntimeError("A managed site with existing fact and operations databases is required")
    with TemporaryDirectory(dir=archive.parent) as tmp, closing(duckdb.connect(str(core.DUCK_DB))) as con:
        con.execute("SET threads=2")
        con.execute("SET temp_directory=?", [tmp])
        active, net = prepare(con, archive, Path(tmp), sha)
        tracking = [name for name in FIELDS if name in active and name.startswith("trk_")]
        with closing(sqlite3.connect(core.OPS_DB.resolve().as_uri()+"?mode=rw", uri=True, timeout=15)) as ops:
            ops.row_factory = sqlite3.Row
            ops.execute("PRAGMA foreign_keys=ON")
            ops.execute("BEGIN IMMEDIATE")
            con.execute("BEGIN")
            try:
                facts = database_receipt(con, sha)
                ledger = database_receipt(ops, sha)
                if ledger is None:
                    ledger = {}
                    for name in FIELDS:
                        if name in active and not name.startswith("trk_"):
                            ledger[name] = merge_age(ops, con) if name == "winit_age" else merge_keyed_sqlite(ops, con, name)
                if facts is None:
                    facts = {name: merge_tracking(con, name) for name in tracking}
                    if "trk_status" in active and con.execute("SELECT 1 FROM information_schema.tables WHERE table_name='trk_missing'").fetchone():
                        facts["trk_status"]["resolved_missing"] = con.execute("""DELETE FROM trk_missing t WHERE EXISTS (
                            SELECT 1 FROM src_trk_status s WHERE s.单号=t.单号)""").fetchone()[0]
                    if tracking:
                        refresh_reports(con, ops)
                    con.execute(f"INSERT INTO {RECEIPT} VALUES (?,?)", [sha, json.dumps(facts)])
                if database_receipt(ops, sha) is None:
                    if tracking:
                        mirrored = alerts.update_alert_mirror(con, ops, computed=False)
                        if mirrored != con.execute("SELECT count(*) FROM fct_alert").fetchone()[0]:
                            raise ValueError("Site alert mirror count mismatch")
                    ops.execute(f"INSERT INTO {RECEIPT} VALUES (?,?)", [sha, json.dumps(ledger)])
                # If the process stops between commits, the next startup uses the DuckDB receipt
                # and retries only SQLite, including the site-specific alert mirror.
                con.execute("COMMIT")
                ops.commit()
            except Exception:
                ops.rollback()
                try:
                    con.execute("ROLLBACK")
                except duckdb.TransactionException:
                    pass
                raise
    return {"sha256": sha, "tables": {**ledger, **facts}, "fee_reconciliation": net}


def queue_directory():
    return datapaths.data_directory() / "carrier-import"


def read_result(directory):
    path = directory / "result.json"
    return json.loads(path.read_text(encoding="utf8")) if path.is_file() else {}


def save_result(directory, data):
    path = directory / "result.next"
    with path.open("w", encoding="utf8") as out:
        json.dump(data, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    path.replace(directory / "result.json")


def sample_stock(archive, sha):
    """Commit at most one deterministic stock row. Leave the full batch queued."""
    from . import core
    if not core.managed_hub_site():
        raise RuntimeError("A managed site is required")
    with archive.open("rb") as stream, TemporaryDirectory(dir=archive.parent) as tmp:
        if digest(stream) != sha:
            raise ValueError("Carrier bundle SHA-256 mismatch")
        stream.seek(0)
        with ZipFile(stream) as z:
            part = json.loads(z.read("manifest.json"))["datasets"]["winit_stock"]["parts"][0]
            path = Path(tmp) / "stock.parquet"
            with z.open(part["file"]) as src, path.open("xb") as dest:
                shutil.copyfileobj(src, dest)
        with closing(duckdb.connect()) as con:
            con.execute("CREATE TEMP TABLE src_winit_stock AS SELECT * FROM read_parquet(?) "
                        "ORDER BY day, warehouse, sku, specification, returns LIMIT 1", [str(path)])
            if con.execute("SELECT count(*) FROM src_winit_stock").fetchone()[0] != 1:
                raise ValueError("Expected one stock row")
            uri = core.OPS_DB.resolve().as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=15)) as ops, ops:
                ops.execute("PRAGMA foreign_keys=ON")
                ops.execute("BEGIN IMMEDIATE")
                counts = merge_keyed_sqlite(ops, con, "winit_stock")
    return {"status": "sample_completed", "sha256": sha, "tables": {"winit_stock": counts}}


def apply_pending():
    directory = queue_directory()
    archive = directory / "pending.zip"
    if not archive.is_file():
        return
    sha = approved_sha()
    if sha == BASELINE_SHA:
        previous = read_result(directory)
        if previous.get("status") == "sample_completed" and previous.get("sha256") == sha:
            return
        try:
            result = sample_stock(archive, sha)
        except Exception as exc:
            result = {"status": "sample_failed", "sha256": sha, "error": type(exc).__name__}
        save_result(directory, result)
        return
    save_result(directory, {"status": "applying", "sha256": sha})
    try:
        result = apply(archive, sha)
    except Exception as exc:
        # Keep the package private and retryable. Schema and data conflicts occur before
        # either database commits. An interrupted two-database commit requires recovery.
        safe_error = str(exc) if isinstance(exc, ImportConflict) else type(exc).__name__
        save_result(directory, {"status": "failed", "sha256": sha, "error": safe_error})
        from . import core
        with closing(duckdb.connect(str(core.DUCK_DB), read_only=True)) as check:
            exists = check.execute("SELECT count(*) FROM information_schema.tables WHERE table_name=?", [RECEIPT]).fetchone()[0]
            committed = exists and check.execute(f"SELECT 1 FROM {RECEIPT} WHERE sha=?", [sha]).fetchone()
        if committed:
            raise RuntimeError("Carrier import requires recovery before opening the site") from exc
        archive.replace(directory / "failed.zip")
        print(f"Carrier history was not applied: {safe_error}", flush=True)
        return
    save_result(directory, {"status": "completed", **result})
    archive.unlink()
