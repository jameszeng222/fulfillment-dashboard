"""Bounded same-site downloads. Read APIs remain available to read-only users."""
import csv
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import json
import re
from urllib.parse import quote

from fastapi import HTTPException, Request, Response

from . import core, ops_auth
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


def csv_cell(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    if re.match(r"\s*[=+@\-＝＋＠－]", value) or re.match(r"^[\t\r\n]", value) or re.fullmatch(r"\d{15,}", value):
        return "'" + value
    return value


def csv_download(user, report, title, rows, fields, *, detail=False, tracks=False):
    if not rows:
        raise HTTPException(404, "当前没有可导出的数据")
    if len(rows) > (200 if detail else MAX_SUMMARY_ROWS):
        raise HTTPException(422, "导出结果过多，请缩小筛选范围")
    text = StringIO(newline="")
    writer = csv.writer(text, quoting=csv.QUOTE_ALL)
    writer.writerow([name for name, _ in fields])
    for row in rows:
        writer.writerow([csv_cell(get(row) if callable(get) else row.get(get)) for _, get in fields])
    if tracks and detail:
        from .trajectory_export import bundle
        selected = [{"order_no": r["履约单号"], "tracking_no": r["快递单号"]} for r in rows] if report == "track" else rows
        content, count = bundle(text.getvalue().encode("utf-8-sig"), selected, title + ".csv")
        record(user, report + "_tracks", len(rows) + count, detail=True)
        return attachment(title + ".zip", content, "application/zip")
    record(user, report, len(rows), detail=detail)
    return attachment(title + ".csv", text.getvalue().encode("utf-8-sig"), "text/csv")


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


def track_download(user, rows, *, tracks=False):
    platform_names = core.platform_names()
    fields = [(key, key) for key in ("履约单号", "快递单号", "物流商", "当前渠道", "C端承运商", "仓库", "目的国中文",
                                     "轨迹状态中文", "轨迹子状态", "运输商代码", "主预警名称", "逐条事件数")]
    fields += [
        ("平台名称", lambda row: platform_names.get(row.get("平台"), row.get("平台"))),
        ("客户下单（北京时间）", "支付时间"), ("履约单创建（北京时间）", "创建时间"), ("出库（北京时间）", "签出时间"),
        ("运输时间", lambda row: duration(row.get("运输分钟"))),
        ("历史预警", lambda row: (row.get("历史预警") or {}).get("rule_cn")),
        ("ERP / WMS 妥投（原始值）", "签收时间"), ("WMS 时间口径", "WMS时间口径"), ("妥投统计来源", "妥投统计来源"),
        ("17TRACK 妥投（当地时间或标注 UTC）", lambda row: local_or_utc(row.get("签收当地时间"), row.get("承运商签收时间"))),
        ("最新轨迹（当地时间或标注 UTC）", lambda row: local_or_utc(row.get("最新事件当地时间"), row.get("最新事件时间"))),
    ]
    return csv_download(user, "track", "履约轨迹-本页", rows, fields, detail=True, tracks=tracks)


def alerts_download(user, rows, *, pending, tracks=False):
    fields = [("履约单号", "order_no"), ("运单号", "tracking_no"), ("预警", "rule_cn"),
              ("履约出库时间（北京时间）", lambda row: row.get("shipped_at") or row.get("shipped_date")),
              ("级别", "level"), ("运输时间", lambda row: duration(row.get("transport_minutes"))),
              ("当前物流渠道", "current_channel"), ("后台物流商", "carrier"), ("异常持续天数", "days")]
    if not pending:
        fields.append(("归档时间", "handle_at"))
    return csv_download(user, "pending_alerts" if pending else "archived_alerts",
                        "预警处理-本页" if pending else "归档预警-本页", rows, fields, detail=True, tracks=tracks)


def channels_download(user, report, day_mode, windows):
    basis = {"paid": "支付到签收", "shipped": "出库到签收", "online": "上网到签收"}[report["basis"]]
    dimension = "自定义渠道" if report["dimension"] == "group" else "C 端渠道"
    day_label = "工作日" if day_mode == "workday" else "自然日"
    rates = "workdayDeliveryRates" if day_mode == "workday" else "deliveryRates"
    fields = [("时效口径", lambda _: basis), ("妥投率计时", lambda _: day_label), (dimension, "channel"),
              ("单量", "orders"), ("有妥投时间", "signed"), ("有效签收样本", "samples"), ("WMS 补算样本", "fallbackSamples"),
              ("平均时效（天）", "avgDays"), ("P90（天）", "p90Days")]
    fields += [(f"{day}天内妥投率（{day_label}，%，按总单量）", lambda row, day=day: (row.get(rates) or {}).get(str(day)))
               for day in windows]
    fields += [("SLA 在途超时", "overdue"), ("SLA 有效签收样本", "sla_samples"), ("SLA达成率（%）", "slaRate")]
    return csv_download(user, "channels", f"渠道时效-{dimension}-{basis}-{day_label}", report["rows"], fields)
