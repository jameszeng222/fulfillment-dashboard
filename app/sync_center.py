"""Display the scheduler's actual cadence and checkpoints without opening DuckDB."""
import json
from . import core, winit

WMS_SECONDS = {"created": 300, "shipped": 300, "signed": 900, "completion": 300, "review": 300, "late": 180, "integrity": 180, "cancel_times": 180}
PERIODS = {"logistics_agent": 1800, "winit_recent": 900, "daily_check": 86400, "track17": 300, "yunexpress": 300, "alerts": 60, "track17_history": 3600, "yunexpress_history": 900,
           **{"winit_" + k: v for k, v in winit.SYNC_INTERVALS.items()}}
CHANNELS = {
    "履约数据": {"wms_created": "创建", "wms_shipped": "签出", "wms_signed": "签收", "wms_completion": "出库后完成确认", "wms_review": "未出库复核", "wms_late": "迟到数据回补", "wms_integrity": "按日对账", "wms_cancel_times": "取消时间补录"},
    "17TRACK": {"track17": "滚动轨迹", "track17_history": "超 5 个月未签收（排除归档）"},
    "云途": {"yunexpress": "近期运费", "yunexpress_history": "历史复核"},
    "万邑通": {"winit_fees": "费用", "winit_stock": "库存", "winit_age": "库龄", "winit_recent": "近期出库增量", "winit_outbounds": "近 7 天出库复核"},
    "站内处理": {"logistics_agent": "物流巡检", "alerts": "预警重算", "daily_check": "站内对账"},
}


def overview(tasks, now):
    tasks = {r["job"]: r for r in tasks if r["job"] != "wms_worker" and not r["job"].startswith("repair_")}
    periods = {**PERIODS, **{"wms_" + k: v for k, v in WMS_SECONDS.items()}}
    channels = dict(CHANNELS)
    known = {job for group in channels.values() for job in group}
    other = sorted((tasks.keys() | periods.keys()) - known)
    if other:
        channels["其他渠道"] = {key: key for key in other}
    snapshots = {}
    checked = review = late = tracking = None
    with core.ops() as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "job_runs" in tables:
            row = db.execute("""SELECT detail FROM job_runs
                WHERE job='17TRACK 滚动更新' AND status='ok' ORDER BY id DESC LIMIT 1""").fetchone()
            if row and row[0]:
                try:
                    tracking = json.loads(row[0]).get("coverage")
                except (ValueError,AttributeError,TypeError):
                    pass
        if "hub_review_stats" in tables:
            stats = db.execute("SELECT eligible,oldest,unseen FROM hub_review_stats WHERE id=1").fetchone()
            review = dict(stats) if stats else None
            if review and "hub_review_missing" in tables:
                review["missing"] = db.execute("SELECT count(*) FROM hub_review_missing WHERE retry_at>unixepoch()").fetchone()[0]
        if "hub_wms_late" in tables:
            late = dict(db.execute("""SELECT count(*) AS windows,
                coalesce(sum(max(gap,0)),0) AS missing,coalesce(sum(max(-gap,0)),0) AS extra
                FROM hub_wms_late WHERE start_ms>=((unixepoch()-60)/3600-72)*3600000""").fetchone())
        if "winit_sync_state" in tables:
            snapshots = dict(db.execute("SELECT dataset,snapshot_day FROM winit_sync_state"))
        if "yunexpress_fee_check" in tables:
            checked = db.execute("SELECT max(checked_at) FROM yunexpress_fee_check").fetchone()[0]

    def describe(key, label):
        row = tasks.get(key, {})
        interval = periods.get(key)
        cursor = row.get("cursor_ms")
        success = row.get("success")
        status = row.get("state") or "unknown"
        lag = None
        overdue = key in ("track17","track17_history","daily_check") and (row.get("due") or 0) > 0
        if key == "wms_review" and review and review.get("missing") and status == "ok":
            status = "check"
        if key == "wms_late" and late and (late["missing"] or late["extra"]) and status == "ok":
            status = "check"
        if key == "wms_integrity" and row.get("due") and status == "ok":
            status = "check"
        if key == "wms_review" and row.get("due"):
            interval = 60
        if key.startswith("wms_") and key != "wms_review" and cursor and interval:
            behind = max(0, now // 60 * 60 - 60 - cursor // 1000)
            lag = behind if behind >= interval or row.get("due") else 0
        if interval and status in ("ok", "running", "waiting"):
            last = success if status == "ok" else row.get("attempted")
            if last and now - last > max(2 * interval, 300):
                status = "stale"
            elif status == "ok" and (lag or overdue):
                status = "check" if key == "daily_check" else "behind"
        return {"job": key, "label": label, "seconds": interval, "status": status, "lag": lag,
                "day": snapshots.get(key[6:]) if key.startswith("winit_") else None,
                "checked": checked if key == "yunexpress" else None,
                "review": review if key == "wms_review" else None,
                "tracking": tracking if key == "track17" else None,
                "late": late if key == "wms_late" else None}

    return [{"name": name, "jobs": [describe(k, v) for k, v in group.items()]}
            for name, group in channels.items()]
