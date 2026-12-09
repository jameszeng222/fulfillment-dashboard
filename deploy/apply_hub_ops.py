"""Validate and atomically replace the bounded business tables in the hub ops.db."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3

ALLOWED = {
    "complaint_month", "complaint_channel", "complaint_tag",
    "winit_stock", "winit_age_daily", "winit_age", "winit_sync_state",
    "winit_fee", "fulfillment_fee_ledger", "winit_package",
}
REQUIRED = {"complaint_month", "winit_stock", "winit_fee"}
TABLE_CAP = 99_999


def apply_package(package: Path, expected_sha: str, target: Path) -> dict:
    if hashlib.sha256(package.read_bytes()).hexdigest() != expected_sha.lower():
        raise ValueError("Package SHA-256 mismatch")
    with closing(sqlite3.connect(package.as_uri() + "?mode=ro", uri=True)) as src:
        if src.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Package failed SQLite integrity check")
        tables = {row[0] for row in src.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        extra = tables - ALLOWED
        if extra:
            raise ValueError(f"Unexpected tables in package: {sorted(extra)}")
        if not REQUIRED.issubset(tables):
            raise ValueError(f"Missing required tables: {sorted(REQUIRED - tables)}")
        counts = {}
        for table in sorted(tables):
            n = src.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            if n > TABLE_CAP:
                raise ValueError(f"{table}: {n} rows exceeds cap")
            counts[table] = n

    tmp = target.with_name(target.name + ".site11-update")
    tmp.unlink(missing_ok=True)
    shutil.copyfile(target, tmp)          # keep users, sessions, alerts and settings
    with closing(sqlite3.connect(tmp)) as dst:
        dst.execute("ATTACH DATABASE ? AS pkg", (str(package.resolve()),))
        try:
            dst.execute("BEGIN IMMEDIATE")
            for table in sorted(tables):
                schema = dst.execute(
                    "SELECT sql FROM pkg.sqlite_schema WHERE type='table' AND name=?", (table,)
                ).fetchone()[0]
                dst.execute(f'DROP TABLE IF EXISTS main."{table}"')
                renamed = schema.replace(f"CREATE TABLE {table}", f'CREATE TABLE main."{table}"', 1)
                if renamed == schema:
                    renamed = schema.replace(f'CREATE TABLE "{table}"', f'CREATE TABLE main."{table}"', 1)
                dst.execute(renamed)
                dst.execute(f'INSERT INTO main."{table}" SELECT * FROM pkg."{table}"')
            dst.commit()
        except Exception:
            dst.rollback()
            raise
        finally:
            dst.execute("DETACH DATABASE pkg")
        if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            tmp.unlink(missing_ok=True)
            raise ValueError("Merged ops.db failed integrity check")
    os.replace(tmp, target)
    return {"applied": sorted(tables), "counts": counts}


def main():
    from deploy.run_site import configure
    from app import core, datapaths
    configure()
    core.OPS_DB = datapaths.operations_database()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    result = apply_package(args.package.resolve(), args.sha256, Path(core.OPS_DB))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
