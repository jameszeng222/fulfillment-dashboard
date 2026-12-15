"""Display the scheduler's actual cadence and checkpoints without opening DuckDB."""
from . import core, winit

WMS_SECONDS = {"created": 300, "shipped": 300, "signed": 900, "review": 300}
PERIODS = {"daily_check": 86400, "track17": 300, "yunexpress": 180, "alerts": 60, "track17_history": 3600, "yunexpress_history": 600,
           **{"winit_" + k: v for k, v in winit.SYNC_INTERVALS.items()}}
CHANNELS = {
    "履约数据": {"wms_created": "创建", "wms_shipped": "签出", "wms_signed": "签收", "wms_review": "未完成单复核"},
    "17TRACK": {"track17": "滚动轨迹", "track17_history": "超 5 个月未签收"},
    "云途": {"yunexpress": "近期运费", "yunexpress_history": "历史复核"},
    "万邑通": {"winit_fees": "费用", "winit_stock": "库存", "winit_age": "库龄", "winit_outbounds": "出库"},
    "站内处理": {"alerts": "预警重算", "daily_check": "站内对账"},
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
    checked = review = None
    with core.ops() as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "hub_review_stats" in tables:
            stats = db.execute("SELECT eligible,oldest,unseen FROM hub_review_stats WHERE id=1").fetchone()
            review = dict(stats) if stats else None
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
        if key.startswith("wms_") and cursor and interval:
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
                "review": review if key == "wms_review" else None}

    return [{"name": name, "jobs": [describe(k, v) for k, v in group.items()]}
            for name, group in channels.items()]
