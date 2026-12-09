"""Export bounded business tables from the source ops.db for the managed hub.

Only recent windows are copied. Each table stays below 100,000 rows; the full fee
ledger, users, sessions, alert handling and credentials never leave the source.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3

TABLE_CAP = 99_999

WINDOWS = ("complaint_month", "complaint_channel", "complaint_tag", "winit_stock",
           "winit_age_daily", "winit_age", "winit_sync_state", "winit_fee",
           "fulfillment_fee_ledger", "winit_package")

INDEXES = {
    "winit_fee": ("CREATE INDEX ix_winit_fee_tracking ON winit_fee(tracking)",
                  "CREATE INDEX ix_winit_fee_charged_at ON winit_fee(charged_at)"),
    "winit_age": ("CREATE INDEX ix_winit_age_day ON winit_age(day, warehouse)",),
    "fulfillment_fee_ledger": ("CREATE INDEX ix_fee_ledger_order ON fulfillment_fee_ledger(order_no)",
                               "CREATE INDEX ix_fee_ledger_tracking ON fulfillment_fee_ledger(tracking)"),
    "winit_package": ("CREATE INDEX ix_winit_package_tracking ON winit_package(tracking)",),
    "winit_stock": ("CREATE INDEX ix_winit_stock_day ON winit_stock(day, warehouse)",),
}


def build(source: Path, output: Path, json_out: Path | None = None) -> dict:
    if output.exists() or output.suffix != ".sqlite3":
        raise ValueError("Use a new .sqlite3 output path")
    fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    manifest = {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tables": {}}
    try:
        with closing(sqlite3.connect((source / "ops.db").as_uri() + "?mode=ro", uri=True)) as src:
            src.execute("BEGIN")
            with closing(sqlite3.connect(output)) as dst:
                dst.execute("ATTACH DATABASE ? AS src", (str((source / "ops.db").resolve()),))
                try:
                    def scalar(sql):
                        return dst.execute(sql).fetchone()[0]

                    stock_day = scalar('SELECT max(day) FROM src."winit_stock"')
                    age_latest = scalar('SELECT max(day) FROM src."winit_age_daily"')
                    age_floor = scalar(f"SELECT date('{age_latest}','-365 day')")
                    raw_age_floor = scalar("SELECT date((SELECT max(day) FROM src.\"winit_age\"),'-7 day')")
                    fee_floor = scalar("SELECT datetime((SELECT max(charged_at) FROM src.\"winit_fee\"),'-3 day')")
                    ledger_floor = scalar("SELECT datetime((SELECT max(charged_at) FROM src.\"fulfillment_fee_ledger\"),'-3 day')")
                    clauses = {
                        "winit_stock": f"day='{stock_day}'",
                        "winit_age_daily": f"day>='{age_floor}'",
                        "winit_age": f"day>='{raw_age_floor}'",
                        "winit_fee": f"charged_at>='{fee_floor}'",
                        "fulfillment_fee_ledger": f"charged_at>='{ledger_floor}'",
                        "winit_package": "outbound IN (SELECT outbound FROM paid_outbounds)",
                    }
                    with dst:
                        dst.execute(
                            'CREATE TEMP TABLE paid_outbounds AS SELECT DISTINCT outbound FROM src."winit_fee" '
                            "WHERE charged_at>=? AND outbound<>''",
                            (fee_floor,),
                        )
                        for table in WINDOWS:
                            where = clauses.get(table)
                            clause = f" WHERE {where}" if where else ""
                            count = dst.execute(f'SELECT count(*) FROM src."{table}"{clause}').fetchone()[0]
                            if count > TABLE_CAP:
                                raise ValueError(f"{table}: {count} rows exceeds cap {TABLE_CAP}")
                            schema = dst.execute(
                                "SELECT sql FROM src.sqlite_schema WHERE type='table' AND name=?", (table,)
                            ).fetchone()[0]
                            dst.execute(f'DROP TABLE IF EXISTS main."{table}"')
                            renamed = schema.replace(f"CREATE TABLE {table}", f'CREATE TABLE main."{table}"', 1)
                            if renamed == schema:
                                renamed = schema.replace(f'CREATE TABLE "{table}"', f'CREATE TABLE main."{table}"', 1)
                            dst.execute(renamed)
                            dst.execute(f'INSERT INTO main."{table}" SELECT * FROM src."{table}"{clause}')
                            for statement in INDEXES.get(table, ()):
                                dst.execute(statement)
                            bounds = {}
                            for column in ("day", "month", "charged_at"):
                                try:
                                    low, high = dst.execute(
                                        f'SELECT min("{column}"), max("{column}") FROM main."{table}"'
                                    ).fetchone()
                                    bounds[column] = [low, high]
                                except sqlite3.Error:
                                    continue
                            manifest["tables"][table] = {"rows": count, "bounds": bounds}
                            print(f"  {table}: {count}", flush=True)
                        if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                            raise ValueError("Package failed integrity check")
                finally:
                    dst.execute("DETACH DATABASE src")
        manifest["sha256"] = hashlib.sha256(output.read_bytes()).hexdigest()
        manifest["bytes"] = output.stat().st_size
    except Exception:
        output.unlink(missing_ok=True)
        raise
    if json_out:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Exported bounded ops tables:", {k: v["rows"] for k, v in manifest["tables"].items()})
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args()
    build(args.source.resolve(), args.output.resolve(), args.json_out)


if __name__ == "__main__":
    main()
