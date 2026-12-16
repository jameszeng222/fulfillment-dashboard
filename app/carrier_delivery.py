"""Prefer carrier delivery instants, with a warehouse-aware WMS fallback."""
from . import core, postnet
from .order_time import wms_clock_basis
from .tracking_archive import EVENT_TABLE as ARCHIVE_EVENTS, TABLE as ARCHIVE


DELIVERED_UTC = '"17TRACK妥投UTC"'
DELIVERED_BJ = '"统计妥投北京时间"'
DELIVERY_SOURCE = '"妥投统计来源"'
WMS_CLOCK = '"WMS时间口径"'
DELIVERY_CLOCK = '"妥投时效终点"'

DOMESTIC_WAREHOUSES = "('JY01','JY02','JY03','XC01','XCWH01','WH01','ZBJ')"


def warehouse_region(column):
    warehouse = f"upper(trim({column}))"
    return f"""CASE WHEN contains({warehouse},'WINIT') OR {warehouse} IN ('MGZYTH01','NF01') THEN 'overseas'
                    WHEN {warehouse} IN {DOMESTIC_WAREHOUSES} THEN 'domestic'
                    ELSE 'unknown' END"""


def _wall_timestamp(value):
    clock_pattern = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]+)?)?"
    return f"try_cast(nullif(regexp_extract({value},'{clock_pattern}'),'') AS TIMESTAMP)"


def domestic_delivery_walls(con, facts):
    """Resolve the original wall clock for the same confirmed 17TRACK delivery instant."""
    has_archive = {"签收时间", "carrier"} <= core.columns(con, ARCHIVE)
    archive_match = f"""
        SELECT c.履约单号,c.单号归一,c.instant,min(h.carrier) AS carrier
        FROM candidates c JOIN {ARCHIVE} h
          ON h.履约单号=c.履约单号 AND h.单号=c.单号归一 AND h.签收时间=c.instant
        WHERE h.回补状态='tracked' GROUP BY 1,2,3 HAVING count(DISTINCT h.carrier)=1
    """ if has_archive else """SELECT 履约单号,单号归一,instant,NULL::INTEGER AS carrier FROM candidates WHERE FALSE"""
    prefer_native = "LEFT JOIN archive_matches h ON c.履约单号=h.履约单号"
    preferred = "h.carrier IS NULL OR h.carrier IS NOT DISTINCT FROM s.carrier"
    sources = []
    if "签收当地时间" in core.columns(con, "trk_status"):
        sources.append(f"""
            SELECT c.履约单号,{_wall_timestamp("s.签收当地时间")} AS local_time,0 AS priority
            FROM candidates c JOIN trk_status s ON s.单号=c.单号归一 AND s.签收时间=c.instant
            {prefer_native} WHERE {preferred}
        """)
    native_fields = core.columns(con, "trk_event")
    if "当地时间" in native_fields:
        same_carrier = "AND (e.运输商代码 IS NULL OR e.运输商代码=s.carrier)" if "运输商代码" in native_fields else ""
        sources.append(f"""
            SELECT c.履约单号,{_wall_timestamp("e.当地时间")} AS local_time,1 AS priority
                FROM candidates c JOIN trk_status s ON s.单号=c.单号归一
            JOIN trk_event e ON e.单号=c.单号归一 AND e.事件时间=c.instant {same_carrier}
            {prefer_native} WHERE ({preferred})
                AND (e.主状态='Delivered' OR starts_with(e.子状态,'Delivered_'))
        """)
    archive_fields = core.columns(con, ARCHIVE_EVENTS)
    if has_archive and "event_time_raw" in archive_fields:
        raw = "try_cast(e.event_time_raw AS JSON)"
        date = f"json_extract_string({raw},'$.date')"
        clock = f"json_extract_string({raw},'$.time')"
        original = _wall_timestamp(f"({date} || ' ' || {clock})")
        wall = f"coalesce({original},{_wall_timestamp('e.event_time_iso')})" if "event_time_iso" in archive_fields else original
        sources.append(f"""
            SELECT c.履约单号,{wall} AS local_time,2 AS priority
            FROM archive_matches c JOIN {ARCHIVE_EVENTS} e
              ON e.tracking_no=c.单号归一 AND e.carrier_code=c.carrier
             AND timezone('UTC',try_cast(e.event_time_utc AS TIMESTAMPTZ))=c.instant
            WHERE e.stage='Delivered' OR starts_with(e.substatus,'Delivered_')
        """)
    if not sources:
        return f"SELECT 履约单号,NULL::TIMESTAMP AS local_time FROM {facts} WHERE FALSE"
    return f"""
        WITH candidates AS MATERIALIZED (
            SELECT 履约单号,单号归一,{DELIVERED_UTC} AS instant FROM {facts}
            WHERE upper(trim(仓库)) IN {DOMESTIC_WAREHOUSES} AND {DELIVERED_UTC} IS NOT NULL
        ), archive_matches AS ({archive_match}), clocks AS ({" UNION ALL ".join(sources)})
        SELECT 履约单号,arg_min(local_time, priority ORDER BY local_time) AS local_time
        FROM clocks WHERE local_time IS NOT NULL GROUP BY 1
    """


def with_delivery_clock(con, facts):
    walls = domestic_delivery_walls(con, "confirmed_deliveries")
    end = f"""CASE WHEN upper(trim(o.仓库)) IN {DOMESTIC_WAREHOUSES} AND o.{DELIVERY_SOURCE}='17TRACK'
                   THEN wall.local_time ELSE o.{DELIVERED_BJ} END"""
    return f"""(
        WITH confirmed_deliveries AS MATERIALIZED (SELECT * FROM {facts}), timed AS (
            SELECT o.* EXCLUDE (物流分钟), {end} AS {DELIVERY_CLOCK}
            FROM confirmed_deliveries o LEFT JOIN ({walls}) wall USING (履约单号)
        )
        SELECT timed.*, {elapsed_minutes("签出时间", DELIVERY_CLOCK)} AS 物流分钟 FROM timed
    )"""


def reporting_facts(con, facts, *, page_only=False):
    return with_delivery_clock(con, confirmed_delivery_facts(con, facts, page_only=page_only))


def elapsed_minutes(start, end):
    # Compare elapsed time, including seconds at SLA boundaries.
    return f"""CASE WHEN {end}>={start}
                THEN date_diff('microsecond',{start},{end}) / 60000000.0 END"""


def transport_minutes(alias, delivered):
    end = f"""CASE WHEN {alias}.{DELIVERED_BJ} IS NOT NULL THEN {alias}.{DELIVERY_CLOCK}
                    WHEN {alias}.已签收=0 AND ({alias}.状态 IS DISTINCT FROM '已完成' OR {alias}.签收时间 IS NOT NULL)
                         AND NOT ({delivered})
                    THEN timezone('Asia/Shanghai', current_timestamp) END"""
    return elapsed_minutes(f"{alias}.签出时间", end)


def confirmed_delivery_facts(con, facts, *, page_only=False):
    where = f"WHERE 单号 IN (SELECT 单号归一 FROM {facts})" if page_only else ""
    statuses = f"(SELECT * FROM trk_status {where})" if where else "trk_status"
    event_fields = core.columns(con, "trk_event")
    if event_fields:
        same_carrier = " AND (e.运输商代码=s.carrier OR e.运输商代码 IS NULL)" if "运输商代码" in event_fields else ""
        native = f"""
            SELECT s.单号,s.carrier,greatest(s.签收时间,max(e.事件时间)) AS delivered
            FROM {statuses} s LEFT JOIN trk_event e
              ON e.单号=s.单号 {same_carrier}
             AND (e.主状态='Delivered' OR starts_with(e.子状态,'Delivered_'))
            GROUP BY s.单号,s.carrier,s.签收时间
            HAVING delivered IS NOT NULL
        """
    else:
        native = f"SELECT 单号,carrier,签收时间 AS delivered FROM {statuses} WHERE 签收时间 IS NOT NULL"

    archive_join = ""
    instant = "n.delivered"
    if "签收时间" in core.columns(con, ARCHIVE):
        archived = f"(SELECT * FROM {ARCHIVE} {where})" if where else ARCHIVE
        archive_join = f"""
            LEFT JOIN (
                SELECT 履约单号,单号,max(carrier) AS carrier,max(签收时间) AS delivered
                FROM {archived} WHERE 回补状态='tracked' AND 签收时间 IS NOT NULL
                GROUP BY 履约单号,单号 HAVING count(DISTINCT carrier)<=1
            ) h ON h.履约单号=o.履约单号 AND h.单号=o.单号归一
        """
        instant = """CASE WHEN h.delivered IS NOT NULL AND h.carrier IS DISTINCT FROM n.carrier
                      THEN h.delivered ELSE greatest(h.delivered,n.delivered) END"""
    station_join, _ = postnet.join(con)
    if station_join:
        instant = f"coalesce(station.instant,{instant})"
    return f"""(
        SELECT f.* EXCLUDE (物流分钟, wms_valid),
               coalesce(f.{DELIVERED_UTC} + INTERVAL '8 hours',f.wms_valid) AS {DELIVERED_BJ},
               CASE WHEN f.{DELIVERED_UTC} IS NOT NULL THEN '17TRACK'
                    WHEN f.wms_valid IS NOT NULL THEN 'WMS' END AS {DELIVERY_SOURCE},
               {elapsed_minutes("f.签出时间", f"coalesce(f.{DELIVERED_UTC} + INTERVAL '8 hours',f.wms_valid)")} AS 物流分钟
        FROM (
            SELECT j.* EXCLUDE (carrier_instant, wms_instant),
                   CASE WHEN (coalesce(j.支付时间,j.创建时间) IS NULL OR
                             j.carrier_instant + INTERVAL '8 hours'>=coalesce(j.支付时间,j.创建时间))
                             AND j.carrier_instant + INTERVAL '8 hours'<=timezone('Asia/Shanghai',current_timestamp)
                        THEN j.carrier_instant END AS {DELIVERED_UTC},
                   CASE WHEN j.已签收=1 AND (coalesce(j.签出时间,j.创建时间,j.支付时间) IS NULL OR
                             j.wms_instant>=coalesce(j.签出时间,j.创建时间,j.支付时间))
                             AND j.wms_instant<=timezone('Asia/Shanghai',current_timestamp)
                        THEN j.wms_instant END AS wms_valid
            FROM (
                SELECT classified.*,
                       CASE classified.{WMS_CLOCK}
                            WHEN '北京时间' THEN classified.签收时间
                            WHEN '目的地当地时间' THEN classified.签收北京时间
                       END AS wms_instant
                FROM (
                    SELECT o.*, {instant} AS carrier_instant, {wms_clock_basis("o")} AS {WMS_CLOCK}
                    FROM {facts} o LEFT JOIN ({native}) n ON n.单号=o.单号归一
                    {archive_join} {station_join}
                ) classified
            ) j
        ) f
    )"""
