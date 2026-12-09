"""Inspect or atomically apply bounded business snapshot/delta updates on the managed hub."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3

from app import core, hub_business

DATASET_TABLES = {
    "complaints": ("complaint_month", "complaint_channel", "complaint_tag"),
    "stock": ("stock_snapshot",),
    "age": ("age_summary",),
    "sku_line": ("sku_line",),
    "fees": ("fee_daily_summary", "fee_charge_daily"),
}

TABLE_CAPS = {
    "complaint_month": 24,
    "complaint_channel": 2000,
    "complaint_tag": 10000,
    "stock_snapshot": 25000,
    "age_summary": 15000,
    "sku_line": 60000,
    "fee_daily_summary": 15000,
    "fee_charge_daily": 50000,
}

TABLE_ORDER = {
    "complaint_month": "month",
    "complaint_channel": "month, channel",
    "complaint_tag": "month, channel, tag",
    "stock_snapshot": "day, warehouse, sku, specification, returns",
    "age_summary": "day, warehouse, band, currency",
    "sku_line": "platform, sku",
    "fee_daily_summary": "source, day, currency, adjustment",
    "fee_charge_daily": "source, day, charge, currency, adjustment",
}

ALLOWED_TABLES = set(TABLE_CAPS) | {"snapshot_meta", "delta_datasets"}


def _canonical_digest(db: sqlite3.Connection, tables: tuple[str, ...]) -> str:
    hasher = hashlib.sha256()
    for name in sorted(tables):
        hasher.update(name.encode("utf-8"))
        hasher.update(b"\0")
        for row in db.execute(f'SELECT * FROM "{name}" ORDER BY {TABLE_ORDER[name]}'):
            hasher.update(json.dumps(list(row), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            hasher.update(b"\n")
    return hasher.hexdigest()


def inspect_snapshot(path: Path | None = None) -> dict:
    target = path or hub_business.snapshot_path()
    if not target.is_file():
        return {}
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
        existing = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        meta = {}
        if "snapshot_meta" in existing:
            for ds, latest, synced, count, digest in db.execute(
                "SELECT dataset, latest_date, synced_at, row_count, digest FROM snapshot_meta ORDER BY dataset"
            ):
                meta[ds] = {"latest_date": latest, "synced_at": synced, "row_count": count, "digest": digest}
        for ds, tables in DATASET_TABLES.items():
            if ds in meta or not set(tables).issubset(existing):
                continue
            row_count = db.execute(f'SELECT count(*) FROM "{tables[0]}"').fetchone()[0]
            meta[ds] = {
                "latest_date": None,
                "synced_at": None,
                "row_count": row_count,
                "digest": _canonical_digest(db, tables),
            }
        return meta


def _validate_staged(staged: Path, expected_sha: str | None) -> tuple[str, list[str], dict[str, int]]:
    if not staged.is_file() or staged.is_symlink():
        raise ValueError("Staged snapshot file is missing or invalid")
    actual_sha = hashlib.sha256(staged.read_bytes()).hexdigest()
    if expected_sha and actual_sha != expected_sha.lower():
        raise ValueError("Staged snapshot SHA-256 mismatch")
    with closing(sqlite3.connect(staged.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Staged snapshot failed SQLite integrity check")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        unexpected = tables - ALLOWED_TABLES
        if unexpected:
            raise ValueError(f"Unexpected tables in staged snapshot: {sorted(unexpected)}")
        if "snapshot_meta" not in tables:
            raise ValueError("Missing snapshot_meta table")
        is_delta = "delta_datasets" in tables
        if is_delta:
            datasets = [r[0] for r in db.execute("SELECT dataset FROM delta_datasets ORDER BY dataset")]
            if not datasets or not set(datasets).issubset(DATASET_TABLES):
                raise ValueError("Invalid delta_datasets content")
        else:
            datasets = sorted(DATASET_TABLES)
            required = {t for ds in datasets for t in DATASET_TABLES[ds]}
            if not required.issubset(tables):
                raise ValueError(f"Missing required tables: {sorted(required - tables)}")
        counts = {}
        for ds in datasets:
            for table in DATASET_TABLES[ds]:
                n = db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                if not 0 < n <= TABLE_CAPS[table]:
                    raise ValueError(f"{table}: row count {n} outside allowed range")
                counts[table] = n
        return ("delta" if is_delta else "full"), datasets, counts


def apply_snapshot(staged: Path, *, expected_sha: str | None = None, target: Path | None = None) -> dict:
    if target is None:
        if not core.managed_hub_site():
            raise RuntimeError("apply_hub_business requires FULFILLMENT_HUB_SITE=true")
        target = hub_business.snapshot_path()
    mode, datasets, counts = _validate_staged(staged, expected_sha)
    if mode == "delta" and not target.is_file():
        raise ValueError("Cannot apply delta when target hub-business.sqlite3 does not exist")

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".site11-update")
    tmp.unlink(missing_ok=True)
    try:
        if mode == "full":
            shutil.copyfile(staged, tmp)
            tmp.chmod(0o600)
        else:
            shutil.copyfile(target, tmp)
            tmp.chmod(0o600)
            with closing(sqlite3.connect(tmp)) as dst:
                dst.execute("ATTACH DATABASE ? AS staged", (str(staged.resolve()),))
                try:
                    dst.execute("BEGIN IMMEDIATE")
                    for ds in datasets:
                        for table in DATASET_TABLES[ds]:
                            create_sql = dst.execute(
                                "SELECT sql FROM staged.sqlite_schema WHERE type='table' AND name=?", (table,)
                            ).fetchone()[0]
                            dst.execute(f'DROP TABLE IF EXISTS main."{table}"')
                            dst.execute(create_sql)
                            dst.execute(f'INSERT INTO main."{table}" SELECT * FROM staged."{table}"')
                    meta_sql = dst.execute(
                        "SELECT sql FROM staged.sqlite_schema WHERE type='table' AND name='snapshot_meta'"
                    ).fetchone()[0]
                    dst.execute(meta_sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
                    for ds in datasets:
                        dst.execute("DELETE FROM main.snapshot_meta WHERE dataset=?", (ds,))
                        dst.execute(
                            "INSERT INTO main.snapshot_meta SELECT * FROM staged.snapshot_meta WHERE dataset=?",
                            (ds,),
                        )
                    dst.commit()
                except Exception:
                    dst.rollback()
                    raise
                finally:
                    dst.execute("DETACH DATABASE staged")
        with closing(sqlite3.connect(tmp.as_uri() + "?mode=ro", uri=True)) as check_db:
            if check_db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Merged snapshot failed SQLite integrity check")
            for ds, tables in DATASET_TABLES.items():
                for table in tables:
                    if not check_db.execute(
                        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)
                    ).fetchone():
                        raise ValueError(f"Merged snapshot missing table {table}")
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    meta = inspect_snapshot(target)
    return {"mode": mode, "applied_datasets": datasets, "counts": counts, "meta": meta}


def bind_runtime_paths():
    """Load the managed site environment, then resolve databases under it (never the repo root)."""
    from deploy.run_site import configure
    from app import core, datapaths
    configure()
    core.DUCK_DB = datapaths.fact_database()
    core.OPS_DB = datapaths.operations_database()
    return core


def main():
    bind_runtime_paths()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("inspect")
    ap = sub.add_parser("apply")
    ap.add_argument("staged", type=Path)
    ap.add_argument("--sha256", required=True)
    args = parser.parse_args()
    if args.cmd == "inspect":
        print(json.dumps(inspect_snapshot(), ensure_ascii=False, sort_keys=True))
    else:
        result = apply_snapshot(args.staged.resolve(), expected_sha=args.sha256)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
