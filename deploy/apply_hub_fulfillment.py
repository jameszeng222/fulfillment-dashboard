"""Inspect watermark or transactionally apply a bounded fulfillment delta on the managed hub."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import duckdb

from app import analytics_snapshot as a, api, channel_timing, core, postnet, rules, track_lookup as tl
from app.carrier_delivery import (DELIVERED_BJ, DELIVERED_UTC, DELIVERY_CLOCK, DELIVERY_SOURCE,
                                  reporting_facts, with_delivery_clock)
from app.delivery_attainment import dispatch_days
import alerts

HARD_ROW_CAP = 99_999
REQUIRED_FILES = ("orders", "items", "clock", "status", "events", "ledger")


def _one(con, sql, params=()):
    return con.execute(sql, params).fetchone()[0]


def _columns(con, table):
    return [row[0] for row in con.execute(f'DESCRIBE "{table}"').fetchall()]


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _fields(cols):
    return ",".join(_quote(col) for col in cols)


def _assign(cols, alias="s"):
    return ",".join(f"{_quote(col)}={alias}.{_quote(col)}" for col in cols)


def _insert(con, table, source_sql, cols=None):
    field_list = _fields(cols or _columns(con, table))
    con.execute(f'INSERT INTO "{table}" ({field_list}) SELECT {field_list} FROM {source_sql}')


def read_watermark() -> dict:
    with core.duck() as con:
        max_created, max_shipped, total_orders, shipped_orders = con.execute(
            "SELECT max(创建日期)::VARCHAR, max(签出时间)::DATE::VARCHAR, count(*), count(签出时间) FROM fct_order"
        ).fetchone()
        max_trk = con.execute("SELECT max(查询时间)::VARCHAR FROM trk_status").fetchone()[0]
        signed_cnt = con.execute(
            "SELECT count(统计妥投北京时间) FROM fct_analytics WHERE 签出时间 IS NOT NULL"
        ).fetchone()[0]
    visible_hits, pending_orders = api._alert_activity()[:2]
    return {
        "max_created": max_created,
        "max_shipped": max_shipped,
        "max_trk_checked": max_trk,
        "orders": total_orders,
        "shipped": shipped_orders,
        "signed": signed_cnt,
        "visible_alerts": visible_hits,
        "pending_orders": pending_orders,
    }


def measures(con) -> dict:
    return {
        "facts": list(con.execute(
            "SELECT count(*), count(签出时间), max(创建日期)::VARCHAR, max(签出时间)::DATE::VARCHAR FROM fct_order"
        ).fetchone()),
        "overview": list(con.execute(
            f"""SELECT count(*), sum(件数), count(统计妥投北京时间),
                       count(*) FILTER (WHERE {dispatch_days()} BETWEEN 0 AND 6)
                FROM fct_analytics o WHERE 签出时间 IS NOT NULL"""
        ).fetchone()),
        "split": list(con.execute(
            """WITH k AS (
                   SELECT DISTINCT coalesce(trim(平台), '') AS platform, trim(订单号) AS order_no
                   FROM fct_analytics WHERE 签出时间 IS NOT NULL AND nullif(trim(订单号), '') IS NOT NULL
               )
               SELECT count(*), count(*) FILTER (WHERE kind <> 'single'),
                      count(*) FILTER (WHERE kind = 'same'), count(*) FILTER (WHERE kind = 'cross')
               FROM fct_analytics_order_groups SEMI JOIN k USING (platform, order_no)"""
        ).fetchone()),
    }


def _load_and_check(con, stage: Path, manifest: dict):
    files_meta = manifest["files"]
    if set(files_meta) != set(REQUIRED_FILES):
        raise ValueError("Unexpected file set in delta manifest")
    for name in REQUIRED_FILES:
        row_count, expected_sha = files_meta[name]
        if not 0 <= row_count <= HARD_ROW_CAP:
            raise ValueError(f"{name}: row count {row_count} outside allowed cap")
        path = stage / f"{name}.parquet"
        path.chmod(0o600)
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha:
            raise ValueError(f"{name}.parquet SHA-256 mismatch")
        con.execute(f"CREATE TEMP TABLE in_{name} AS SELECT * FROM read_parquet(?)", [str(path)])
        if _one(con, f"SELECT count(*) FROM in_{name}") != row_count:
            raise ValueError(f"{name}: parquet row count mismatch")

    if _one(con, "SELECT count(DISTINCT 履约单号) FROM in_orders") != files_meta["orders"][0]:
        raise ValueError("Duplicate order numbers in delta")
    if _one(con, "SELECT count(*) FROM in_items ANTI JOIN (SELECT 履约单号 FROM in_orders WHERE has_items) USING (履约单号)") != 0:
        raise ValueError("Orphan item rows in delta")
    if _one(con, """SELECT count(*) FROM (SELECT 履约单号, count(*) AS n FROM in_items GROUP BY 1) r
                    RIGHT JOIN (SELECT * FROM in_orders WHERE has_items) o USING (履约单号)
                    WHERE r.n IS DISTINCT FROM o.明细行数""") != 0:
        raise ValueError("Item line counts do not match fct_order.明细行数")
    if _one(con, "SELECT count(*) - count(DISTINCT 履约单号) FROM in_clock") != 0:
        raise ValueError("Duplicate delivery clock rows")
    if _one(con, "SELECT count(*) - count(DISTINCT 单号) FROM in_status") != 0:
        raise ValueError("Duplicate tracking status rows")
    if _one(con, "SELECT count(*) FROM in_clock ANTI JOIN in_orders USING (履约单号)") != 0:
        raise ValueError("Orphan delivery clock rows")
    if _one(con, "SELECT count(*) FROM in_status t ANTI JOIN in_orders s ON t.单号 = s.单号归一") != 0:
        raise ValueError("Orphan tracking status rows")
    if _one(con, "SELECT count(*) FROM in_events e ANTI JOIN in_status t ON t.单号 = e.单号 AND t.签收时间 = e.事件时间") != 0:
        raise ValueError("Orphan delivery event rows")
    if _one(con, "SELECT count(*) FROM (SELECT * FROM in_orders WHERE NOT has_items) ANTI JOIN fct_order USING (履约单号)") != 0:
        raise ValueError("History-only order update refers to missing order")

    new_cnt = _one(con, "SELECT count(*) FROM in_orders ANTI JOIN fct_order USING (履约单号)")
    upd_cnt = _one(con, "SELECT count(*) FROM in_orders SEMI JOIN fct_order USING (履约单号)")
    print(f"Checked fulfillment delta: new={new_cnt}, updated={upd_cnt}, status={files_meta['status'][0]}, events={files_meta['events'][0]}", flush=True)


def _apply_tables(con, files_meta: dict):
    con.execute("""
        CREATE TEMP TABLE groups_scope AS
        SELECT coalesce(trim(o.平台), '') AS platform, trim(o.订单号) AS order_no
        FROM fct_order o SEMI JOIN in_orders USING (履约单号) WHERE nullif(trim(o.订单号), '') IS NOT NULL
        UNION
        SELECT coalesce(trim(平台), ''), trim(订单号)
        FROM in_orders WHERE nullif(trim(订单号), '') IS NOT NULL
    """)
    con.execute("CREATE TEMP TABLE new_orders AS SELECT s.* FROM in_orders s ANTI JOIN fct_order USING (履约单号)")
    con.execute("CREATE TEMP TABLE changed_orders AS SELECT s.* FROM in_orders s SEMI JOIN fct_order USING (履约单号)")

    order_cols = _columns(con, "fct_order")
    hist_cols = [c for c in ("状态", "签收时间", "签收北京时间", "签收时区", "签收校验截止", "物流分钟", "已签收", "WMS签收异常") if c in order_cols]
    for pred, cols in (("s.has_items", [c for c in order_cols if c != "履约单号"]), ("NOT s.has_items", hist_cols)):
        con.execute(f"UPDATE fct_order o SET {_assign(cols)} FROM changed_orders s WHERE {pred} AND o.履约单号 = s.履约单号")
    _insert(con, "fct_order", "new_orders")

    raw = "履约单明细"
    raw_cols = _columns(con, raw)
    item_cols = set(_columns(con, "in_items"))
    for label, src, order in (
        ("old_items", f'"{raw}" r SEMI JOIN (SELECT 履约单号 FROM in_orders WHERE has_items) USING (履约单号)', "r.rowid"),
        ("new_items", "in_items r", "r.创建时间_ts, r.数量, r.签出时间_ts"),
    ):
        con.execute(f"CREATE TEMP TABLE {label} AS SELECT r.*, row_number() OVER (PARTITION BY r.履约单号, r.sku, r.批次码 ORDER BY {order}) AS seq FROM {src}")
    proj = ",".join(f'{"s" if k in item_cols else "o"}.{_quote(k)} AS {_quote(k)}' for k in raw_cols)
    con.execute(f"""
        CREATE TEMP TABLE merged_items AS
        SELECT {proj} FROM new_items s
        LEFT JOIN old_items o ON s.履约单号 = o.履约单号 AND s.sku IS NOT DISTINCT FROM o.sku
                             AND s.批次码 IS NOT DISTINCT FROM o.批次码 AND s.seq = o.seq
    """)
    con.execute(f'DELETE FROM "{raw}" WHERE 履约单号 IN (SELECT 履约单号 FROM in_orders WHERE has_items)')
    _insert(con, raw, "merged_items")
    con.execute(f"""
        UPDATE "{raw}" r
        SET 出库单状态 = s.状态,
            签收时间 = coalesce(s.签收时间::VARCHAR, r.签收时间),
            签收时间_ts = coalesce(s.签收时间, r.签收时间_ts)
        FROM changed_orders s
        WHERE NOT s.has_items AND r.履约单号 = s.履约单号
          AND (r.出库单状态 IS DISTINCT FROM s.状态 OR (s.签收时间 IS NOT NULL AND r.签收时间_ts IS DISTINCT FROM s.签收时间))
    """)

    con.execute("DELETE FROM fct_delivery_clock WHERE 履约单号 IN (SELECT 履约单号 FROM in_orders)")
    _insert(con, "fct_delivery_clock", "in_clock")

    con.execute("""
        CREATE TEMP TABLE status_to_apply AS
        SELECT s.* FROM in_status s LEFT JOIN trk_status o USING (单号)
        WHERE o.单号 IS NULL
           OR ((o.查询时间 IS NULL OR s.查询时间 > o.查询时间)
               AND NOT (o.是否签收 IS TRUE AND s.是否签收 IS DISTINCT FROM TRUE))
    """)
    sc = _columns(con, "trk_status")
    s_fields = _fields(sc)
    s_updates = ",".join(f"{_quote(k)}=excluded.{_quote(k)}" for k in sc if k != "单号")
    con.execute(f"INSERT INTO trk_status ({s_fields}) SELECT {s_fields} FROM status_to_apply ON CONFLICT (单号) DO UPDATE SET {s_updates}")
    con.execute("DELETE FROM trk_missing WHERE 单号 IN (SELECT 单号 FROM status_to_apply)")

    key = ("单号", "运输商代码", "事件时间", "主状态", "子状态", "描述", "地点", "事件承运商")
    eq = " AND ".join(f"t.{_quote(k)} IS NOT DISTINCT FROM e.{_quote(k)}" for k in key)
    con.execute(f"""
        CREATE TEMP TABLE fresh_events AS
        SELECT e.* FROM in_events e
        WHERE NOT EXISTS (SELECT 1 FROM trk_event t WHERE t.单号 = e.单号 AND t.运输商代码 IS NOT DISTINCT FROM e.运输商代码 AND t.事件键 = e.事件键)
          AND NOT EXISTS (SELECT 1 FROM trk_event t WHERE {eq})
    """)
    _insert(con, "trk_event", "fresh_events")

    if DELIVERY_CLOCK.strip('"') not in _columns(con, a.TABLE):
        con.execute(f"CREATE TEMP TABLE old_delivery_clock AS SELECT 履约单号, {DELIVERY_CLOCK}, 物流分钟 FROM {with_delivery_clock(con, a.TABLE)}")
        con.execute(f"ALTER TABLE {a.TABLE} ADD COLUMN {DELIVERY_CLOCK} TIMESTAMP")
        con.execute(f"UPDATE {a.TABLE} o SET {DELIVERY_CLOCK} = s.{DELIVERY_CLOCK}, 物流分钟 = s.物流分钟 FROM old_delivery_clock s WHERE o.履约单号 = s.履约单号")

    ac = _columns(con, a.TABLE)
    analytics_proj = ",".join(
        "s.measured_minutes AS 物流分钟" if k == "物流分钟"
        else f"s.source_clock AS {DELIVERY_CLOCK}" if k == DELIVERY_CLOCK.strip('"')
        else f"{core.last_mile_sql('s.C端承运商')} AS C端承运商" if k == "C端承运商"
        else f"o.{_quote(k)}" if k == "状态"
        else f"s.{_quote(k)}"
        for k in ac
    )
    con.execute(f"""
        CREATE TEMP TABLE next_analytics AS
        SELECT {analytics_proj} FROM in_orders s JOIN fct_order o USING (履约单号)
        WHERE o.状态 IS DISTINCT FROM '已取消'
    """)
    con.execute(f"DELETE FROM {a.TABLE} WHERE 履约单号 IN (SELECT 履约单号 FROM in_orders)")
    _insert(con, a.TABLE, "next_analytics")

    con.execute(f"DELETE FROM {a.SPLIT_TABLE} g USING groups_scope s WHERE g.platform = s.platform AND g.order_no = s.order_no")
    con.execute(f"""
        INSERT INTO {a.SPLIT_TABLE} (platform, order_no, kind)
        SELECT k.platform, k.order_no,
               CASE WHEN count(*) = 1 THEN 'single'
                    WHEN min(nullif(upper(trim(o.仓库)), '')) <> max(nullif(upper(trim(o.仓库)), '')) THEN 'cross'
                    WHEN count(nullif(trim(o.仓库), '')) = count(*) THEN 'same'
                    ELSE 'unknown' END
        FROM {a.TABLE} o JOIN groups_scope k
          ON k.platform = coalesce(trim(o.平台), '') AND k.order_no = trim(o.订单号)
        GROUP BY 1, 2
    """)
    con.execute(f"UPDATE {a.INFO} SET archive_version = ?", [channel_timing.transport_archive_version()])

    con.execute("CREATE TEMP TABLE track_scope AS SELECT o.* FROM fct_order o SEMI JOIN in_orders USING (履约单号)")
    # Both WMS and offline deltas must use hub evidence after merging local facts.
    postnet.refresh(con, "track_scope")
    if core.columns(con, postnet.TABLE) and con.execute(
            f"SELECT 1 FROM track_scope o WHERE {postnet.channel('o')} LIMIT 1").fetchone():
        con.execute(f"CREATE TEMP TABLE station_scope AS SELECT o.* FROM track_scope o WHERE {postnet.channel('o')}")
        measured = reporting_facts(con, "station_scope", page_only=True)
        columns = ("物流分钟", DELIVERED_BJ, DELIVERED_UTC, DELIVERY_CLOCK, DELIVERY_SOURCE)
        assignments = ",".join(f"{field}=n.{field}" for field in columns)
        con.execute(f"UPDATE {a.TABLE} a SET {assignments} FROM {measured} n WHERE n.履约单号=a.履约单号")
    con.execute("CREATE TEMP TABLE next_track AS " + tl.projection(con, orders="track_scope"))
    assert _one(con, "SELECT count(*) FROM next_track") == files_meta["orders"][0]
    con.execute(f"DELETE FROM {tl.TABLE} WHERE 履约单号 IN (SELECT 履约单号 FROM in_orders)")
    _insert(con, tl.TABLE, "next_track")

    _insert(con, "sync_ledger", "(SELECT s.* FROM in_ledger s ANTI JOIN sync_ledger t USING (sha256))")
    return {
        "new_orders": _one(con, "SELECT count(*) FROM new_orders"),
        "updated_orders": _one(con, "SELECT count(*) FROM changed_orders"),
        "applied_statuses": _one(con, "SELECT count(*) FROM status_to_apply"),
        "new_events": _one(con, "SELECT count(*) FROM fresh_events"),
    }


def apply_delta(stage: Path, *, dry_run: bool = False) -> dict:
    assert core.managed_hub_site() and core.DUCK_DB.is_file() and core.OPS_DB.is_file()
    manifest = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("unchanged"):
        print("UNCHANGED: nothing to apply")
        return {"unchanged": True}

    with closing(duckdb.connect(str(core.DUCK_DB), read_only=dry_run)) as con:
        _load_and_check(con, stage, manifest)
        if dry_run:
            return {"checked": True, "files": {k: v[0] for k, v in manifest["files"].items()}}
        expected = manifest["expected"]
        with closing(sqlite3.connect(core.OPS_DB, timeout=15)) as ops:
            con.execute("BEGIN")
            ops.execute("BEGIN IMMEDIATE")
            try:
                started = core.now_iso()
                counts = _apply_tables(con, manifest["files"])
                actual = measures(con)
                diff = {k: [actual[k], expected[k]] for k in expected if actual[k] != expected[k]}
                if actual["facts"][2:] != expected["facts"][2:]:
                    raise RuntimeError(f"Date cutoff mismatch after apply: {actual['facts']} vs {expected['facts']}")
                hits, primary = alerts.calculate(con, None, *rules.load_settings(ops))
                if not 0 < hits < 150000:
                    raise RuntimeError(f"Unexpected alert hit count: {hits}")
                if _one(con, "SELECT count(*) - count(DISTINCT (履约单号, 规则)) FROM computed_alerts") != 0:
                    raise RuntimeError("Duplicate alerts computed")
                con.execute("CREATE OR REPLACE TABLE fct_alert AS SELECT * FROM computed_alerts")
                alerts.write_order_alert(con)
                assert alerts.update_alert_mirror(con, ops) == hits
                ops.execute(
                    "INSERT INTO job_runs (job, started_at, finished_at, status, detail) VALUES (?,?,?,?,?)",
                    (
                        "中枢增量同步", started, core.now_iso(), "ok",
                        json.dumps({"cutoff": actual["facts"][2], **counts, "hits": hits, "primary": primary}),
                    ),
                )
                con.execute("COMMIT")
                ops.commit()
            except Exception:
                ops.rollback()
                try:
                    con.execute("ROLLBACK")
                except duckdb.Error:
                    pass
                raise
    return {"applied": True, "counts": counts, "measures": actual, "diff": diff, "hits": hits, "primary": primary}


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
    sub.add_parser("watermark")
    ck = sub.add_parser("check")
    ck.add_argument("stage", type=Path)
    ap = sub.add_parser("apply")
    ap.add_argument("stage", type=Path)
    args = parser.parse_args()
    if args.cmd == "watermark":
        print(json.dumps(read_watermark(), ensure_ascii=False, sort_keys=True))
    elif args.cmd == "check":
        print(json.dumps(apply_delta(args.stage.resolve(), dry_run=True), ensure_ascii=False, sort_keys=True))
    else:
        print(json.dumps(apply_delta(args.stage.resolve(), dry_run=False), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
