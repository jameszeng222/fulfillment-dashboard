"""Materialize rule inputs. Evaluate time-sensitive states at read time."""
from functools import lru_cache
from itertools import islice
from pathlib import Path

import duckdb
import pandas as pd

from . import report_snapshots, trajectory_rules as rules


DISPLAY = ("site", "anchor_at", "anchor_text", "due", "deadline", "event_at", "event_text", "checked_at")
FIELDS = ("rule", "name", "order_no", "number", "waybill", "warehouse", "channel", "lastmile",
          "shipped_at", "expires", "completed", "checked", *DISPLAY)


def _utc(moment):
    return moment.astimezone(rules.UTC).replace(tzinfo=None) if moment is not None else None


def _records(con, config, groups, numbers):
    condition = "AND o.单号归一 IN (SELECT unnest(?::VARCHAR[]))" if numbers is not None else ""
    filters = [numbers] if numbers is not None else []
    for rule, orders, _, all_events, checks in rules.rule_orders(con, config, groups, condition, filters):
        fields = rules._rule_fields(rule)
        for order in orders:
            _, number, _, warehouse, _, _, shipped = order
            events = all_events.get(number, ())
            deadline = rules.prepare_deadline(rule, fields, shipped, warehouse, events)
            if deadline is None:
                continue
            if deadline is rules.UNKNOWN_CLOCK:
                yield rule.key, rule.name, *order, None, None, None, *(None for _ in DISPLAY)
                continue
            checked = checks.get(number)
            actual = rules.first_completion(rule, fields[2], deadline.start, events)
            display = rules.describe_deadline(deadline, actual, checked)
            yield (rule.key, rule.name, *order, _utc(deadline.expires), _utc(actual[0]) if actual else None,
                   _utc(checked), *(display[key] for key in DISPLAY))


def build(con, config, groups, destination, previous=None, numbers=None):
    columns = ",".join(f"{name} {'TIMESTAMP' if name in ('shipped_at','expires','completed','checked') else 'VARCHAR'}"
                       for name in FIELDS)
    con.execute(f"CREATE OR REPLACE TEMP TABLE prepared_trajectory ({columns})")
    if previous is not None:
        con.execute(f"""INSERT INTO prepared_trajectory SELECT {','.join(FIELDS)}
            FROM read_parquet(?) WHERE number NOT IN (SELECT unnest(?::VARCHAR[]))""", [str(previous), numbers])
    records = _records(con, config, groups, numbers)
    for batch in iter(lambda: list(islice(records, 50_000)), []):
        con.register("trajectory_batch", pd.DataFrame.from_records(batch, columns=FIELDS))
        try:
            con.execute("INSERT INTO prepared_trajectory SELECT * FROM trajectory_batch")
        finally:
            con.unregister("trajectory_batch")
    target = Path(destination).as_posix().replace("'", "''")
    con.execute(f"COPY (SELECT * FROM prepared_trajectory ORDER BY shipped_at) TO '{target}' (FORMAT parquet)")


def read(snapshot, config, groups, lower, upper, asof):
    source = report_snapshots.path_for(snapshot, report_snapshots.TRACK, report_snapshots.rules_key(config, groups))
    if not source.is_file():
        return None
    try:
        return _read(source, config.model_dump_json(), lower, upper, asof)
    except (duckdb.Error, OSError):
        return None


@lru_cache(maxsize=8)
def _read(source, payload, lower, upper, asof):
    with duckdb.connect(config={"threads": 2}) as con:
        return evaluate(con, source, rules.Configuration.model_validate_json(payload), lower, upper, asof)


def evaluate(con, source, config, lower, upper, asof):
    limits = "".join(f" AND shipped_at{op}?" for op, bound in ((">=", lower), ("<", upper)) if bound is not None)
    params = [bound for bound in (lower, upper) if bound is not None]
    con.execute(f"""
        CREATE TEMP TABLE evaluated_trajectory AS
        SELECT p.* REPLACE (
            CASE WHEN completed<=now.utc THEN event_at END AS event_at,
            CASE WHEN completed<=now.utc THEN event_text END AS event_text
        ), CASE
            WHEN expires IS NULL THEN 'unknown_clock'
            WHEN now.utc<expires THEN 'pending'
            WHEN completed<=now.utc THEN CASE WHEN completed<expires THEN 'on_time' ELSE 'late' END
            WHEN checked>=expires THEN 'missing'
            ELSE 'unverified'
        END AS state
        FROM read_parquet(?) p CROSS JOIN (SELECT ?::TIMESTAMP AS utc, ?::TIMESTAMP AS beijing) now
        WHERE shipped_at<=now.beijing{limits}
    """, [str(source), _utc(asof), asof.astimezone(rules.BEIJING).replace(tzinfo=None), *params])
    counts = rules.rule_counts(config)
    for rule, state, count in con.execute("SELECT rule,state,count(*) FROM evaluated_trajectory GROUP BY rule,state").fetchall():
        counts[rule][state] = count
    rows = con.execute(f"""SELECT rule,name,order_no,number,waybill,warehouse,channel,lastmile,shipped_at,
        state,{','.join(DISPLAY)}
        FROM evaluated_trajectory WHERE state IN ('late','missing')
        ORDER BY date_trunc('minute',shipped_at) DESC,order_no DESC,rule DESC""")
    columns = [col[0] for col in rows.description]
    output = [dict(zip(columns, row, strict=True)) for row in rows.fetchall()]
    for row in output:
        row["shipped_at"] = row["shipped_at"].isoformat(sep=" ", timespec="minutes")
    return list(counts.values()), output
