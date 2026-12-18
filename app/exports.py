"""Bounded same-site downloads. Read APIs remain available to read-only users."""
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
import re
from urllib.parse import quote

from fastapi import HTTPException, Request, Response

from . import core, ops_auth, postnet
from .filter_time import REPORTING_WEEKS, time_bounds

MAX_DETAIL_SCOPE = 2_000
DETAIL_DAILY_LIMIT = 5_000  # Shared by the site's shipment and alert downloads.
MAX_SUMMARY_ROWS = 1_000


def authorize(request: Request):
    user = core.require_capability(request, "export")
    ops_auth.require_csrf(request, strict=True)
    if len(request.scope["query_string"]) > 16_384:
        raise HTTPException(422, "导出筛选条件过长，请缩小筛选范围")
    return user


def require_detail_period(start, end, month, week):
    """Require an explicit period no longer than 31 days for detail downloads."""
    if start and end:
        lower, upper = time_bounds(start, end)
        first = lower.date() if isinstance(lower, datetime) else lower
        last = (upper - (timedelta(minutes=1) if isinstance(upper, datetime) else timedelta(days=1)))
        last = last.date() if isinstance(last, datetime) else last
        if (last - first).days < 31:
            return
    elif not start and not end:
        months, weeks = core.filter_values(month), core.filter_values(week)
        if len(months) == 1 and re.fullmatch(r"\d{4}-\d{2}", months[0]):
            try:
                date.fromisoformat(months[0] + "-01")
            except ValueError:
                pass
            else:
                return
        if weeks and all(value in REPORTING_WEEKS for value in weeks):
            if (max(REPORTING_WEEKS[value][1] for value in weeks) -
                    min(REPORTING_WEEKS[value][0] for value in weeks)).days <= 31:
                return
    raise HTTPException(422, "导出明细前请选择一个月、31 天以内的周次或起止日期")


def outside_detail_scope():
    return HTTPException(422, f"筛选范围超过 {MAX_DETAIL_SCOPE} 条，请缩小范围后导出本页")


def record(user, report, rows, *, detail=False):
    with core.ops() as db:
        if detail:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS dashboard_export_usage (day TEXT PRIMARY KEY, rows INTEGER NOT NULL)")
            day = datetime.now(timezone.utc).date().isoformat()
            current = db.execute("SELECT rows FROM dashboard_export_usage WHERE day=?", (day,)).fetchone()
            if (current[0] if current else 0) + rows > DETAIL_DAILY_LIMIT:
                raise HTTPException(429, "本站今日明细导出额度已用完")
            db.execute("""INSERT INTO dashboard_export_usage(day,rows) VALUES (?,?)
                          ON CONFLICT(day) DO UPDATE SET rows=rows+excluded.rows""", (day, rows))
        core.audit(user["username"], "dashboard_export", report, {"rows": rows}, connection=db)


def attachment(filename, content, media_type):
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename, safe=""),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })


def workbook(headers, values, *, freeze_panes="B2"):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.utils import get_column_letter

    book = Workbook(write_only=True)
    sheet = book.create_sheet("数据")
    sheet.freeze_panes = freeze_panes
    for index, label in enumerate(headers, 1):
        sheet.column_dimensions[get_column_letter(index)].width = (
            48 if label in ("最新轨迹","轨迹描述") else 26 if "时间" in label or "单号" in label else 19)
    sheet.append(headers)
    for row in values:
        cells = []
        for label, value in zip(headers, row):
            if value is not None and ("单号" in label or label == "邮编"):
                value = str(value).lstrip("'")
            if isinstance(value, str):
                # Force literal strings, including numbers, formula prefixes and Excel error tokens.
                cell = WriteOnlyCell(sheet, value=ILLEGAL_CHARACTERS_RE.sub("", value))
                cell.data_type = "s"
                cell.number_format = "@"
                cells.append(cell)
            else:
                cells.append(value)
        sheet.append(cells)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def spreadsheet(user, report, title, rows, fields, *, detail=False, tracks=False):
    if not rows:
        raise HTTPException(404, "当前没有可导出的数据")
    if len(rows) > (200 if detail else MAX_SUMMARY_ROWS):
        raise HTTPException(422, "导出结果过多，请缩小筛选范围")
    content = workbook([name for name, _ in fields],
                       ([get(row) if callable(get) else row.get(get) for _, get in fields] for row in rows),
                       freeze_panes="E2" if report == "channel_rates" else "B2")
    if tracks and detail:
        from .trajectory_export import bundle
        selected = [{"order_no": r["履约单号"], "tracking_no": r["快递单号"]} for r in rows] if report == "track" else rows
        content, count = bundle(content, selected, title + ".xlsx")
        record(user, report + "_tracks", len(rows) + count, detail=True)
        return attachment(title + ".zip", content, "application/zip")
    record(user, report, len(rows), detail=detail)
    return attachment(title + ".xlsx", content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def config_download(user, config):
    payload = {**config, "exportedAt": datetime.now(timezone.utc).isoformat()}
    record(user, "channel_groups", len(config["groups"]))
    return attachment("自定义渠道.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n", "application/json")


def duration(value):
    if value is None or value < 0:
        return ""
    days, remaining = divmod(int(value), 1440)
    hours, minutes = divmod(remaining, 60)
    return f"{days} 天 {hours} 小时" if days else f"{hours} 小时 {minutes} 分钟" if hours else f"{minutes} 分钟"


def local_or_utc(local, utc):
    if local:
        return local
    return f"{str(utc).replace('T', ' ')[:19]} UTC" if utc else ""


def enrich(rows, *, alerts=False):
    """One bounded lookup. Never attach a replacement shipment's events to an old alert."""
    from contextlib import closing
    from .waybill import normalized
    from . import track_lookup

    if not rows or not core.DUCK_DB.is_file():
        return
    ids = [r["order_no" if alerts else "履约单号"] for r in rows]
    with closing(core.duck()) as db:
        fields = core.columns(db, "履约单明细")
        if not fields or not core.columns(db, "fct_order"):
            return
        meta = ", ".join(f"""any_value(nullif(trim("{col}"),'')) AS "{label}" """
                         if col in fields else f'NULL AS "{label}"'
                         for col,label in [("转单号","转单号"),("省、州","州"),("城市","城市"),("邮编","邮编")])
        event = ", t.最新描述,t.最新事件当地时间,t.最新事件时间,t.地点,t.状态中文,t.状态,t.子状态"
        join = f"LEFT JOIN {track_lookup.TABLE} t ON t.履约单号=o.履约单号"
        if not alerts or not core.columns(db, track_lookup.TABLE):
            event = join = ""
        cursor = db.execute(f"""
            WITH wanted AS (SELECT unnest(?::VARCHAR[]) AS 履约单号),
            items AS (SELECT 履约单号,{meta} FROM 履约单明细 SEMI JOIN wanted USING(履约单号) GROUP BY 1)
            SELECT o.履约单号,o.快递单号,o.仓库,o.C端承运商,coalesce(o.目的国中文,o.目的国) AS 国家,
                   i.转单号,i.州,i.城市,i.邮编 {event}
            FROM fct_order o SEMI JOIN wanted USING(履约单号)
            LEFT JOIN items i USING(履约单号) {join}""", [ids])
        columns = [d[0] for d in cursor.description]
        lookup = {r[0]:dict(zip(columns,r)) for r in cursor.fetchall()}
    for key, row in zip(ids, rows):
        item = lookup.get(key)
        if not item:
            continue
        number = row.get("tracking_no" if alerts else "快递单号")
        if number and normalized(number) != normalized(item["快递单号"]):
            continue
        for field in ("C端承运商","国家","转单号","州","城市","邮编"):
            if item.get(field):
                row[field] = item[field]
        if alerts:
            row.update(最新描述=item.get("最新描述"),最新事件当地时间=item.get("最新事件当地时间"),
                       最新事件时间=item.get("最新事件时间"),地点=item.get("地点"),
                       轨迹状态中文=item.get("状态中文") or item.get("状态") or row.get("track_status"),
                       轨迹子状态=item.get("子状态") or row.get("track_sub"))


LOGISTICS = [
    ("C端渠道",lambda r:r.get("C端承运商") or r.get("last_mile")),("转单号","转单号"),
    ("国家",lambda r:r.get("国家") or r.get("目的国中文") or r.get("country")),
    ("州","州"),("城市","城市"),("邮编","邮编"),("最新轨迹","最新描述"),
    ("最新轨迹时间",lambda r:local_or_utc(r.get("最新事件当地时间"),r.get("最新事件时间"))),
    ("最新轨迹地点","地点"),("最新状态",lambda r:r.get("轨迹状态中文") or r.get("轨迹状态") or r.get("track_status")),
]


def track_download(user, rows, *, tracks=False):
    enrich(rows)
    platform_names = core.platform_names()
    fields = [(key, key) for key in ("履约单号", "快递单号", "物流商", "当前渠道", "C端承运商", "仓库", "目的国中文",
                                     "轨迹状态中文", "轨迹子状态", "运输商代码", "主预警名称", "逐条事件数")]
    fields += [
        ("履约状态", "状态"),
        ("平台名称", lambda row: platform_names.get(row.get("平台"), row.get("平台"))),
        ("客户下单（北京时间）", "支付时间"), ("履约单创建（北京时间）", "创建时间"), ("出库（北京时间）", "签出时间"),
        ("运输时间", lambda row: duration(row.get("运输分钟"))),
        ("历史预警", lambda row: (row.get("历史预警") or {}).get("rule_cn")),
        ("ERP / WMS 妥投（原始值）", "签收时间"), ("WMS 时间口径", "WMS时间口径"), ("妥投统计来源", "妥投统计来源"),
        ("妥投判定", lambda row: "PostNet 到站视同妥投（官方待自提）" if row.get("轨迹子状态")==postnet.SUB else
                     "PostNet 明确签收" if row.get("轨迹子状态")==postnet.RECEIPT else ""),
        ("轨迹妥投（当地时间或标注 UTC）", lambda row: local_or_utc(row.get("签收当地时间"), row.get("承运商签收时间"))),
    ] + LOGISTICS
    return spreadsheet(user, "track", "履约轨迹-本页", rows, fields, detail=True, tracks=tracks)


def alerts_download(user, rows, *, pending, tracks=False):
    fields = [("履约单号", "order_no"), ("运单号", "tracking_no"), ("预警", "rule_cn"),
              ("履约出库时间（北京时间）", lambda row: row.get("shipped_at") or row.get("shipped_date")),
              ("级别", "level"), ("运输时间", lambda row: duration(row.get("transport_minutes"))),
              ("当前物流渠道", "current_channel"), ("后台物流商", "carrier"), ("异常持续天数", "days")]
    # Keep multiple alerts in the same order as the on-screen badges.
    for row in rows:
        if len(row.get("hits", [])) > 1:
            for field in ("rule_cn", "level", "days"):
                row[field] = " / ".join(str(h[field]) if h[field] is not None else "—" for h in row["hits"])
    enrich(rows, alerts=True)
    fields += LOGISTICS
    if not pending:
        fields.append(("归档时间", "handle_at"))
    return spreadsheet(user, "pending_alerts" if pending else "archived_alerts",
                        "预警处理-本页" if pending else "归档预警-本页", rows, fields, detail=True, tracks=tracks)


def channels_download(user, report, day_mode, windows, *, rates_only=False):
    basis = {"paid": "支付到签收", "created": "创建到签收", "shipped": "出库到签收", "online": "上网到签收"}[report["basis"]]
    dimension = "自定义渠道" if report["dimension"] == "group" else "C 端渠道"
    day_label = "工作日" if day_mode == "workday" else "自然日"
    rates = "workdayDeliveryRates" if day_mode == "workday" else "deliveryRates"
    fields = [("时效口径", lambda _: basis), ("妥投率计时" if rates_only else "时效与妥投率计时", lambda _: day_label), (dimension, "channel"),
              ("单量", "orders"), ("有妥投时间", "signed"), ("有效签收样本", "samples"), ("WMS 补算样本", "fallbackSamples"),
              ("平均时效（天）", "workdayAvgDays" if day_mode == "workday" else "avgDays"),
              ("P90（天）", "workdayP90Days" if day_mode == "workday" else "p90Days")]
    if rates_only:
        fields = fields[:4]
        counts = "workdayDeliveryCounts" if day_mode == "workday" else "deliveryCounts"
        for day in windows:
            fields.extend([
                (f"{day}天内妥投单量", lambda row, d=str(day): row[counts][d]),
                (f"{day}天内妥投率（%）", lambda row, d=str(day): row[rates][d]),
            ])
        return spreadsheet(user, "channel_rates", f"渠道N天妥投率-{dimension}-{basis}-{day_label}", report["rows"], fields)
    fields.extend([("曾预警单量","alertOrders"),("轨迹异常率（%）","alertRate"),
                   ("24小时上网率（%）",lambda r:round(r["online24hCount"]*100/r["online24hSamples"],2)
                    if r.get("online24hSamples") else None)])
    fields += [(f"{day}天内妥投率（{day_label}，%，按总单量）", lambda row, day=day: (row.get(rates) or {}).get(str(day)))
               for day in windows]
    fields += [("SLA 在途超时", "overdue"), ("SLA 有效签收样本", "sla_samples"), ("SLA达成率（%）", "slaRate")]
    return spreadsheet(user, "channels", f"渠道时效-{dimension}-{basis}-{day_label}", report["rows"], fields)
