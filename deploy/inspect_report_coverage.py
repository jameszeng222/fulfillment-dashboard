"""Report aggregate coverage of the SQLite tables behind the hub's business reports."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3


OPS_TABLES = {
    "complaint_month": "month",
    "complaint_channel": "month",
    "complaint_tag": "month",
    "winit_stock": "day",
    "winit_age": "day",
    "winit_age_daily": "day",
    "winit_fee": "charged_at",
    "fulfillment_fee_ledger": "charged_at",
    "winit_package": None,
    "winit_sync_state": "synced_at",
}
SNAPSHOT_TABLES = {
    "complaint_month": "month",
    "complaint_channel": "month",
    "complaint_tag": "month",
    "stock_snapshot": "day",
    "age_summary": "day",
    "fee_daily_summary": "day",
    "fee_charge_daily": "day",
    "sku_line": None,
}


def inspect_database(path, tables):
    if not path.exists():
        return {"status": "missing_database"}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        existing = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        report = {}
        for table, column in tables.items():
            if table not in existing:
                report[table] = {"status": "missing_table"}
                continue
            # SQLite can interpret a double-quoted unknown column as a literal.
            if column and column not in {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}:
                report[table] = {"status": "missing_column", "column": column}
                continue
            fields = f', min("{column}"), max("{column}")' if column else ""
            count, *bounds = db.execute(f'SELECT count(*){fields} FROM "{table}"').fetchone()
            report[table] = {"status": "present" if count else "empty", "rows": count}
            if column:
                report[table].update(column=column, first=bounds[0], last=bounds[1])
        return {"status": "opened", "tables": report}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ops-db", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path)
    args = parser.parse_args()
    try:
        report = {"ops": inspect_database(args.ops_db, OPS_TABLES)}
        if args.snapshot:
            report["snapshot"] = inspect_database(args.snapshot, SNAPSHOT_TABLES)
    except (OSError, sqlite3.Error) as error:
        parser.exit(1, f"Cannot read the requested database: {error}\n")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if any(section["status"] == "missing_database" for section in report.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
