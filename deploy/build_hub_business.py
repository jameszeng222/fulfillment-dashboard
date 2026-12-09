"""Build bounded business report snapshots or table-level deltas for the managed hub.

Never copies raw operations credentials, users, or large raw fee detail tables.
Fee data is aggregated on the source side using exact Decimal sums.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from openpyxl import load_workbook

from app.complaints import SCHEMA as COMPLAINT_SCHEMA

BUSINESS_SCHEMA = COMPLAINT_SCHEMA + """
CREATE TABLE IF NOT EXISTS sku_line (
    platform TEXT NOT NULL, sku TEXT NOT NULL, line TEXT NOT NULL,
    PRIMARY KEY (platform, sku)
);
CREATE TABLE IF NOT EXISTS stock_snapshot (
    day TEXT NOT NULL, warehouse TEXT NOT NULL, warehouse_name TEXT NOT NULL,
    sku TEXT NOT NULL, name TEXT NOT NULL, specification TEXT NOT NULL, returns TEXT NOT NULL,
    onhand INTEGER, available INTEGER, pending INTEGER, frozen INTEGER, inbound INTEGER,
    PRIMARY KEY (day, warehouse, sku, specification, returns)
);
CREATE TABLE IF NOT EXISTS age_summary (
    day TEXT NOT NULL, warehouse TEXT NOT NULL, warehouse_name TEXT NOT NULL,
    band INTEGER NOT NULL, currency TEXT NOT NULL, units INTEGER NOT NULL,
    PRIMARY KEY (day, warehouse, band, currency)
);
CREATE TABLE IF NOT EXISTS fee_daily_summary (
    source TEXT NOT NULL, day TEXT NOT NULL, currency TEXT NOT NULL, adjustment INTEGER NOT NULL,
    rows INTEGER NOT NULL, billed INTEGER NOT NULL, amount TEXT NOT NULL,
    PRIMARY KEY (source, day, currency, adjustment)
);
CREATE TABLE IF NOT EXISTS fee_charge_daily (
    source TEXT NOT NULL, day TEXT NOT NULL, charge TEXT NOT NULL, name TEXT NOT NULL,
    currency TEXT NOT NULL, adjustment INTEGER NOT NULL,
    rows INTEGER NOT NULL, billed INTEGER NOT NULL, amount TEXT NOT NULL,
    PRIMARY KEY (source, day, charge, currency, adjustment)
);
CREATE TABLE IF NOT EXISTS snapshot_meta (
    dataset TEXT PRIMARY KEY, latest_date TEXT, synced_at TEXT,
    row_count INTEGER NOT NULL, digest TEXT NOT NULL
);
"""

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

TABLE_COLUMNS = {
    "complaint_month": ("month", "imported_at"),
    "complaint_channel": ("month", "channel", "shipped", "consultations", "negative"),
    "complaint_tag": ("month", "channel", "tag", "consultations"),
    "stock_snapshot": (
        "day", "warehouse", "warehouse_name", "sku", "name", "specification", "returns",
        "onhand", "available", "pending", "frozen", "inbound",
    ),
    "age_summary": ("day", "warehouse", "warehouse_name", "band", "currency", "units"),
    "sku_line": ("platform", "sku", "line"),
    "fee_daily_summary": ("source", "day", "currency", "adjustment", "rows", "billed", "amount"),
    "fee_charge_daily": ("source", "day", "charge", "name", "currency", "adjustment", "rows", "billed", "amount"),
}


class DecimalSum:
    def __init__(self):
        self.total = Decimal(0)

    def step(self, value):
        if value is not None:
            text = str(value).strip()
            if text:
                self.total += Decimal(text)

    def finalize(self):
        return format(self.total.quantize(Decimal("0.01")), "f")


def canonical_digest(tables_rows: dict[str, list[tuple]]) -> str:
    hasher = hashlib.sha256()
    for name in sorted(tables_rows):
        hasher.update(name.encode("utf-8"))
        hasher.update(b"\0")
        for row in tables_rows[name]:
            hasher.update(json.dumps(list(row), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            hasher.update(b"\n")
    return hasher.hexdigest()


def _checked_rows(src, sql, params, limit, label):
    rows = src.execute(sql + " LIMIT ?", (*params, limit + 1)).fetchall()
    if len(rows) > limit:
        raise ValueError(f"{label}: row count exceeds bounded limit ({limit})")
    return rows


def _extract_source(source: Path):
    ops_path = source / "ops.db"
    if not ops_path.is_file():
        raise FileNotFoundError(f"Missing source ops.db: {ops_path}")
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    with closing(sqlite3.connect(ops_path.as_uri() + "?mode=ro", uri=True)) as src:
        src.create_aggregate("decsum", 1, DecimalSum)
        src.execute("BEGIN")

        sync_times = {}
        if src.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='winit_sync_state'").fetchone():
            sync_times = dict(src.execute("SELECT dataset, synced_at FROM winit_sync_state").fetchall())

        complaint_month = _checked_rows(
            src, "SELECT month, imported_at FROM complaint_month ORDER BY month", (),
            TABLE_CAPS["complaint_month"], "complaint_month",
        )
        complaint_channel = _checked_rows(
            src, "SELECT month, channel, shipped, consultations, negative FROM complaint_channel ORDER BY month, channel",
            (), TABLE_CAPS["complaint_channel"], "complaint_channel",
        )
        complaint_tag = _checked_rows(
            src, "SELECT month, channel, tag, consultations FROM complaint_tag ORDER BY month, channel, tag",
            (), TABLE_CAPS["complaint_tag"], "complaint_tag",
        )
        if not complaint_month:
            raise ValueError("complaint_month: missing data")

        stock_rows = _checked_rows(
            src,
            """SELECT day, warehouse, warehouse_name, sku, name, specification, returns,
                      onhand, available, pending, frozen, inbound
               FROM winit_stock
               WHERE day=(SELECT max(day) FROM winit_stock)
               ORDER BY day, warehouse, sku, specification, returns""",
            (), TABLE_CAPS["stock_snapshot"], "stock_snapshot",
        )
        if not stock_rows:
            raise ValueError("stock_snapshot: missing data")

        age_rows = _checked_rows(
            src,
            """SELECT day, warehouse, warehouse_name, band, currency, units
               FROM winit_age_daily
               WHERE regular_rows>0 AND day>=date((SELECT max(day) FROM winit_age_daily), '-365 day')
               ORDER BY day, warehouse, band, currency""",
            (), TABLE_CAPS["age_summary"], "age_summary",
        )
        if not age_rows:
            raise ValueError("age_summary: missing data")

        # Server-side aggregated fee summaries across WINIT, 3PE, and YunExpress (no raw detail rows).
        fee_daily = _checked_rows(
            src,
            """SELECT source, day, currency, adjustment, rows, billed, amount FROM (
                   SELECT 'winit' AS source, substr(charged_at, 1, 10) AS day,
                          upper(trim(currency)) AS currency,
                          CASE WHEN adjustment THEN 1 ELSE 0 END AS adjustment,
                          count(*) AS rows,
                          count(DISTINCT coalesce(nullif(outbound,''), nullif(tracking,''), id)) AS billed,
                          decsum(amount) AS amount
                   FROM winit_fee
                   WHERE length(charged_at)>=10 AND substr(charged_at,5,1)='-' AND substr(charged_at,8,1)='-'
                   GROUP BY 1, 2, 3, 4
                   UNION ALL
                   SELECT trim(source) AS source, substr(charged_at, 1, 10) AS day,
                          upper(trim(currency)) AS currency,
                          CASE WHEN adjustment THEN 1 ELSE 0 END AS adjustment,
                          count(*) AS rows,
                          count(DISTINCT coalesce(nullif(order_no,''), nullif(outbound,''), nullif(tracking,''), id)) AS billed,
                          decsum(amount) AS amount
                   FROM fulfillment_fee_ledger
                   WHERE trim(source) IN ('3PE', 'yunexpress')
                     AND length(charged_at)>=10 AND substr(charged_at,5,1)='-' AND substr(charged_at,8,1)='-'
                   GROUP BY 1, 2, 3, 4
               ) ORDER BY source, day, currency, adjustment""",
            (), TABLE_CAPS["fee_daily_summary"], "fee_daily_summary",
        )
        fee_charge = _checked_rows(
            src,
            """SELECT source, day, charge, name, currency, adjustment, rows, billed, amount FROM (
                   SELECT 'winit' AS source, substr(charged_at, 1, 10) AS day,
                          trim(charge) AS charge, max(trim(name)) AS name,
                          upper(trim(currency)) AS currency,
                          CASE WHEN adjustment THEN 1 ELSE 0 END AS adjustment,
                          count(*) AS rows,
                          count(DISTINCT coalesce(nullif(outbound,''), nullif(tracking,''), id)) AS billed,
                          decsum(amount) AS amount
                   FROM winit_fee
                   WHERE length(charged_at)>=10 AND substr(charged_at,5,1)='-' AND substr(charged_at,8,1)='-'
                   GROUP BY 1, 2, 3, 5, 6
                   UNION ALL
                   SELECT trim(source) AS source, substr(charged_at, 1, 10) AS day,
                          trim(charge) AS charge, max(trim(name)) AS name,
                          upper(trim(currency)) AS currency,
                          CASE WHEN adjustment THEN 1 ELSE 0 END AS adjustment,
                          count(*) AS rows,
                          count(DISTINCT coalesce(nullif(order_no,''), nullif(outbound,''), nullif(tracking,''), id)) AS billed,
                          decsum(amount) AS amount
                   FROM fulfillment_fee_ledger
                   WHERE trim(source) IN ('3PE', 'yunexpress')
                     AND length(charged_at)>=10 AND substr(charged_at,5,1)='-' AND substr(charged_at,8,1)='-'
                   GROUP BY 1, 2, 3, 5, 6
               ) ORDER BY source, day, charge, currency, adjustment""",
            (), TABLE_CAPS["fee_charge_daily"], "fee_charge_daily",
        )
        if not fee_daily or not fee_charge:
            raise ValueError("fees: missing aggregated fee rows")

    pairs: dict[tuple[str, str], set[str]] = defaultdict(set)
    wb_path = source / "reference" / "sku-product-lines.xlsx"
    with closing(load_workbook(wb_path, read_only=True, data_only=True)) as workbook:
        sheet = workbook["SKU品线清单"]
        if not sheet.max_row or not 1 < sheet.max_row <= TABLE_CAPS["sku_line"] + 1:
            raise ValueError("SKU mapping outside import limit")
        rows_iter = sheet.values
        header = next(rows_iter)
        positions = [header.index(key) for key in ("所属平台", "实发SKU", "品线")]
        for idx, row in enumerate(rows_iter, 1):
            if idx > TABLE_CAPS["sku_line"]:
                raise ValueError("SKU mapping outside import limit")
            values = [str(row[pos]).strip() if row[pos] is not None else "" for pos in positions]
            if all(values):
                if any(len(v) > 120 for v in values):
                    raise ValueError("SKU mapping value too long")
                pairs[values[0].upper(), values[1].upper()].add(values[2])
    sku_rows = sorted((p, s, next(iter(v))) for (p, s), v in pairs.items() if len(v) == 1)
    if not sku_rows:
        raise ValueError("Missing usable SKU mappings")
    conflicts = sum(len(v) > 1 for v in pairs.values())
    wb_mtime = datetime.fromtimestamp(wb_path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")

    data = {
        "complaint_month": complaint_month,
        "complaint_channel": complaint_channel,
        "complaint_tag": complaint_tag,
        "stock_snapshot": stock_rows,
        "age_summary": age_rows,
        "sku_line": sku_rows,
        "fee_daily_summary": fee_daily,
        "fee_charge_daily": fee_charge,
    }
    meta = {
        "complaints": {
            "latest_date": max(r[0] for r in complaint_month),
            "synced_at": max(r[1] for r in complaint_month),
            "row_count": len(complaint_channel),
            "digest": canonical_digest({k: data[k] for k in DATASET_TABLES["complaints"]}),
        },
        "stock": {
            "latest_date": stock_rows[0][0],
            "synced_at": sync_times.get("stock") or now_iso,
            "row_count": len(stock_rows),
            "digest": canonical_digest({"stock_snapshot": stock_rows}),
        },
        "age": {
            "latest_date": max(r[0] for r in age_rows),
            "synced_at": sync_times.get("age") or now_iso,
            "row_count": len(age_rows),
            "digest": canonical_digest({"age_summary": age_rows}),
        },
        "sku_line": {
            "latest_date": wb_mtime[:10],
            "synced_at": wb_mtime,
            "row_count": len(sku_rows),
            "digest": canonical_digest({"sku_line": sku_rows}),
        },
        "fees": {
            "latest_date": max(r[1] for r in fee_daily),
            "synced_at": sync_times.get("fees") or now_iso,
            "row_count": len(fee_charge),
            "digest": canonical_digest({k: data[k] for k in DATASET_TABLES["fees"]}),
        },
    }
    return data, meta, conflicts


def build(source: Path, output: Path, *, delta_from: dict | None = None, json_out: Path | None = None):
    if output.exists() or output.suffix != ".sqlite3":
        raise ValueError("Use a new .sqlite3 output path")
    data, meta, conflicts = _extract_source(source)

    if delta_from is not None:
        changed = [
            ds for ds in sorted(DATASET_TABLES)
            if not isinstance(delta_from.get(ds), dict) or delta_from[ds].get("digest") != meta[ds]["digest"]
        ]
        mode = "delta"
    else:
        changed = sorted(DATASET_TABLES)
        mode = "full"

    if mode == "delta" and not changed:
        summary = {"mode": "delta", "unchanged": True, "changed_datasets": [], "meta": meta, "conflicts": conflicts}
        if json_out is not None:
            json_out.parent.mkdir(parents=True, exist_ok=True)
            json_out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("UNCHANGED: all business datasets match remote digests")
        return summary

    output.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with closing(sqlite3.connect(output)) as dst:
            dst.executescript(BUSINESS_SCHEMA)
            if mode == "delta":
                dst.execute("CREATE TABLE delta_datasets (dataset TEXT PRIMARY KEY)")
            with dst:
                for ds in changed:
                    if mode == "delta":
                        dst.execute("INSERT INTO delta_datasets VALUES (?)", (ds,))
                    for table in DATASET_TABLES[ds]:
                        rows = data[table]
                        placeholders = ",".join("?" for _ in TABLE_COLUMNS[table])
                        dst.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
                    info = meta[ds]
                    dst.execute(
                        "INSERT INTO snapshot_meta VALUES (?,?,?,?,?)",
                        (ds, info["latest_date"], info["synced_at"], info["row_count"], info["digest"]),
                    )
                assert dst.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    except Exception:
        output.unlink(missing_ok=True)
        raise

    sha = hashlib.sha256(output.read_bytes()).hexdigest()
    summary = {
        "mode": mode,
        "unchanged": False,
        "changed_datasets": changed,
        "output": str(output),
        "bytes": output.stat().st_size,
        "sha256": sha,
        "tables": {t: len(data[t]) for ds in changed for t in DATASET_TABLES[ds]},
        "meta": {ds: meta[ds] for ds in changed},
        "conflicts": conflicts,
    }
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Built {mode} business snapshot ({summary['bytes']} bytes, changed={changed}): {summary['tables']}")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--delta-from", type=Path, help="JSON file of remote dataset digests for incremental sync")
    parser.add_argument("--json-out", type=Path, help="Optional manifest JSON output path")
    args = parser.parse_args()
    remote_meta = json.loads(args.delta_from.read_text(encoding="utf-8")) if args.delta_from else None
    build(args.source.resolve(), args.output.resolve(), delta_from=remote_meta, json_out=args.json_out)


if __name__ == "__main__":
    main()
