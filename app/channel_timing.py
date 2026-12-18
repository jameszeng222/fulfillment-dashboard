"""Timing bases and the earliest recorded transport scan from local tracking stores."""
from contextlib import closing
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Literal

import duckdb
import pandas as pd

from . import core
from .carrier_delivery import DOMESTIC_WAREHOUSES


TimingBasis = Literal["paid", "created", "shipped", "online"]
ONLINE_START = "CASE WHEN scan.start_at>=o.创建时间 THEN scan.start_at END"
_archive_cache_lock = Lock()


def timing_start(basis, with_scans, online_start=ONLINE_START):
    online = f"WHEN 'online' THEN {online_start}" if with_scans else ""
    return f"""CASE coalesce({basis},'shipped')
               WHEN 'paid' THEN o.支付时间
               WHEN 'shipped' THEN o.签出时间
               {online} END"""


def workday_minutes(start, end, days_per_week="5"):
    """Elapsed weekday minutes between timestamps expressed on their reporting clocks."""
    day_us = 86_400_000_000

    def within_week(timestamp):
        weekday = f"isodow({timestamp})"
        return f"""(least({weekday}-1,{days_per_week})*{day_us} +
                   CASE WHEN {weekday}<={days_per_week} THEN
                       date_diff('microsecond',date_trunc('day',{timestamp}),{timestamp})
                   ELSE 0 END)"""

    full_weeks = f"date_diff('week',date_trunc('week',{start}),date_trunc('week',{end}))"
    return f"(({full_weeks}*{days_per_week}*{day_us} + {within_week(end)} - {within_week(start)}) / 60000000.0)"


DISPATCH_HOURS = (5, 9, 13, 17, 21, 25, 30)


def warehouse_schedule(column):
    warehouse = f"upper(trim({column}))"
    return f"""CASE WHEN {warehouse} IN {DOMESTIC_WAREHOUSES} THEN 'cn'
                    WHEN {warehouse} IN ('USKY3-WINIT','USKY3-WINIT-03','USKY3') THEN 'east'
                    WHEN {warehouse} IN ('USWC2-WINIT','USWC2','MGZYTH01') THEN 'west'
                    WHEN {warehouse} = 'NF01' THEN 'za' END"""


def warehouse_clock(stamp, schedule):
    """Convert a Beijing timestamp to the dispatch warehouse's civil time."""
    instant = f"timezone('Asia/Shanghai', {stamp})"
    return f"""CASE {schedule}
            WHEN 'east' THEN timezone('America/New_York', {instant})
            WHEN 'west' THEN timezone('America/Los_Angeles', {instant})
            WHEN 'za' THEN timezone('Africa/Johannesburg', {instant})
            ELSE {stamp} END"""


def dispatch_fields():
    """Source timestamps are Beijing wall clocks. Never use the recipient's time zone."""
    return f"""o.签出时间 IS NOT NULL AS dispatched,
               o.创建时间 AS started_bj,
               coalesce(o.签出时间, current_timestamp AT TIME ZONE 'Asia/Shanghai') AS ended_bj,
               {warehouse_schedule("o.仓库")} AS schedule"""


def dispatch_clocks():
    """Local weekend boundaries follow the site's time zone, including US daylight saving."""
    return f"""localized AS (
        SELECT *, {warehouse_clock("started_bj", "schedule")} AS started_local, {warehouse_clock("ended_bj", "schedule")} AS ended_local,
               CASE WHEN schedule='cn' THEN 6 ELSE 5 END AS workdays
        FROM scoped
    ), timed AS (
        SELECT *,
            CASE WHEN ended_bj>=started_bj THEN
                date_diff('microsecond',started_bj,ended_bj)/60000000.0 END AS elapsed_min,
            CASE WHEN ended_bj>=started_bj AND schedule IS NOT NULL THEN
                {workday_minutes("started_local", "ended_local", "workdays")} END AS weekday_min
        FROM localized
    )"""


def dispatch_counts():
    fields = ["count(*) FILTER (WHERE dispatched) AS dispatched_count"]
    for clock in ("elapsed", "weekday"):
        fields.append(f"count({clock}_min) FILTER (WHERE dispatched) AS {clock}_samples")
        fields.append(f"round(avg({clock}_min) FILTER (WHERE dispatched)/60, 2) AS {clock}_avg")
        for hour in DISPATCH_HOURS:
            fields.extend([
                f"count(*) FILTER (WHERE dispatched AND {clock}_min <= {hour * 60}) AS {clock}_hit{hour}",
                f"count(*) FILTER (WHERE NOT dispatched AND {clock}_min > {hour * 60}) AS {clock}_late{hour}",
            ])
    return ", ".join(fields)


def dispatch_summary(row):
    """Keep unexpired pending orders out of each deadline's denominator."""
    result = {"shipped": row.pop("dispatched_count")}
    for clock in ("elapsed", "weekday"):
        samples = row.pop(f"{clock}_samples")
        windows = {}
        for hour in DISPATCH_HOURS:
            hits = row.pop(f"{clock}_hit{hour}")
            assessed = samples + row.pop(f"{clock}_late{hour}")
            windows[str(hour)] = {"hits": hits, "assessed": assessed,
                                  "rate": round(100 * hits / assessed, 1) if assessed else None}
        result[clock] = {"samples": samples, "avgHours": row.pop(f"{clock}_avg"), "windows": windows}
    return result


_TRANSPORT_STAGES = "'PickedUp','Departure','Arrival'"
_TRANSPORT_SUBSTATUSES = "'InTransit_PickedUp','InTransit_Departure','InTransit_Arrival'," \
    "'InTransit_CustomsProcessing','InTransit_CustomsReleased','InTransit_Other'"


def _transport_scan(stage, substatus, description):
    return f"""({stage} IN ({_TRANSPORT_STAGES}) OR {substatus} IN ({_TRANSPORT_SUBSTATUSES}))
        AND lower(coalesce({description},'')) NOT LIKE '%awaiting item%'
        AND lower(coalesce({description},'')) NOT LIKE '%label created%'
        AND lower(coalesce({description},'')) NOT LIKE '%information sent%'
        AND lower(coalesce({description},'')) NOT LIKE '%information received%'
        AND lower(coalesce({description},'')) NOT LIKE '%electronic information submitted%'"""


@lru_cache(maxsize=1)
def _archive_scans(path, version):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as archive:
        if not archive.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_events'").fetchone():
            return None
        scans = pd.read_sql_query(f"""
            SELECT tracking_no, min(event_time_utc) AS scan_utc
            FROM tracking_events
            WHERE event_time_utc IS NOT NULL AND {_transport_scan('stage', 'substatus', 'description')}
            GROUP BY tracking_no HAVING count(DISTINCT carrier_code)=1
        """, archive)
    scans["scan_utc"] = pd.to_datetime(
        scans["scan_utc"], format="ISO8601", utc=True, errors="coerce"
    ).dt.tz_localize(None)
    return scans


def _archive_version(path):
    stat = path.stat()
    try:
        wal = path.with_name(path.name + "-wal").stat()
        journal = (wal.st_size, wal.st_mtime_ns) if wal.st_size else ()
    except FileNotFoundError:
        journal = ()
    return hashlib.sha256(repr((1, stat.st_ino, stat.st_size, stat.st_mtime_ns, journal)).encode()).hexdigest()


def transport_archive_version(facts_path=None):
    archive = Path(facts_path or core.DUCK_DB).with_name("17TRACK历史轨迹.sqlite3")
    try:
        return _archive_version(archive)
    except FileNotFoundError:
        return None


def _archive_transport_source(con, archive):
    """Reuse the exact SQLite aggregate across preview restarts."""
    cache = archive.with_name(".17track-transport-scans.parquet")
    version = _archive_version(archive)
    with _archive_cache_lock:
        if cache.is_file():
            try:
                stored = con.execute("""
                    SELECT decode(value) FROM parquet_kv_metadata(?) WHERE decode(key)='archive_version'
                """, [str(cache)]).fetchone()
                if stored == (version,):
                    path = cache.as_posix().replace("'", "''")
                    return f"SELECT tracking_no, scan_utc FROM read_parquet('{path}')"
            except duckdb.Error:
                pass
        scans = _archive_scans(archive, version)
        if scans is None:
            return None
        con.register("archive_transport_scans", scans)
        if _archive_version(archive) == version:
            temporary = None
            try:
                with NamedTemporaryFile(dir=archive.parent, suffix=".parquet", delete=False) as file:
                    temporary = Path(file.name)
                con.execute(f"""
                    COPY archive_transport_scans TO ?
                    (FORMAT PARQUET, KV_METADATA {{ archive_version: '{version}' }})
                """, [str(temporary)])
                os.replace(temporary, cache)
            except (OSError, duckdb.Error):
                # Read-only installations can still use the in-process aggregate.
                pass
            finally:
                if temporary:
                    temporary.unlink(missing_ok=True)
        return "SELECT tracking_no, scan_utc FROM archive_transport_scans"


def online_scan_join(con, waybill="o.单号归一", *, scope=None):
    """Match by normalized waybill. Return a single China-time scan per waybill."""
    sources = []
    if core.columns(con, "trk_milestone"):
        sources.append(f"""
            SELECT 单号 AS tracking_no, 时间 AS scan_utc FROM trk_milestone
            WHERE 时间 IS NOT NULL AND 节点 IN ({_TRANSPORT_STAGES})
        """)
    if core.columns(con, "trk_event"):
        sources.append(f"""
            SELECT 单号 AS tracking_no, 事件时间 AS scan_utc FROM trk_event
            WHERE 事件时间 IS NOT NULL AND {_transport_scan('主状态', '子状态', '描述')}
        """)
    db_path = con.execute("SELECT path FROM duckdb_databases() WHERE database_name=current_database()").fetchall()[0][0]
    archive = Path(db_path or core.DUCK_DB).with_name("17TRACK历史轨迹.sqlite3")
    if archive.is_file():
        source = _archive_transport_source(con, archive)
        if source:
            sources.append(source)
    if not sources:
        return "LEFT JOIN (SELECT NULL::TIMESTAMP AS start_at) scan ON false"
    if scope not in (None, "carrier_scope", "in_orders", "alert_orders"):
        raise ValueError("Invalid online scan scope")
    restrict = f"SEMI JOIN {scope} i ON scans.tracking_no=i.单号归一" if scope else ""
    return f"""LEFT JOIN (
        SELECT tracking_no, min(scan_utc)::TIMESTAMP + INTERVAL '8 hours' AS start_at
        FROM ({" UNION ALL ".join(sources)}) scans {restrict} GROUP BY tracking_no
    ) scan ON scan.tracking_no={waybill}"""
