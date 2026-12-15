"""Site-authenticated access to the fixed WMS fulfillment import."""
from datetime import datetime
from contextlib import closing
import traceback
from time import time
from typing import Literal

import anyio
from fastapi import APIRouter, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, StrictBool

from . import permissions, core, hub_progress, ops_auth, wms_fulfillment
from .hub_writer import exclusive
from .sync_center import WMS_SECONDS as INTERVAL, overview
from .ops_assistant import PrivateJSON
from .ops_gateway import GatewayError
from deploy.import_wms_fulfillment import apply

router = APIRouter(default_response_class=PrivateJSON)
_lock = anyio.Lock()


class Window(BaseModel):
    start: AwareDatetime
    end: AwareDatetime
    apply: StrictBool = False
    lane: Literal["created", "shipped", "signed"] = "created"


def failure_summary(job, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    print("WMS_failure", job, type(exc).__name__, exc.code if isinstance(exc, GatewayError) else "-",
          [(f.name, f.lineno) for f in frames[-4:]], flush=True)


def authorize(request, *, write=True):
    if not core.managed_hub_site():
        raise HTTPException(404)
    user = core.require_capability(request, "sync")
    if user.get("openTest") or user.get("preview"):
        raise HTTPException(403, "请用有同步权限的站点账号登录。")
    if write:
        ops_auth.require_csrf(request, strict=True)
    return user


@router.get("/api/wms/sync-status")
def sync_status(request: Request):
    authorize(request, write=False)
    tasks = hub_progress.status()
    for row in tasks:
        if row["job"].startswith("repair_") and row["cursor_ms"]:
            lane = row["job"][7:]
            if lane in REPAIR_START:
                origin = int(datetime.fromisoformat(REPAIR_START[lane]).timestamp()*1000)
                done = max(0, row["cursor_ms"]-origin)
                row["percent"] = round(100*done/max(1,done+(row["due"] or 0)*1000), 1)
    now = int(time())
    heartbeat = next((r["success"] for r in tasks if r["job"] == "wms_worker"), None)
    return {"tasks": tasks, "now": now, "worker": bool(heartbeat and 0 <= now - heartbeat < 150),
            "channels": overview(tasks, now)}


@router.post("/api/wms/fulfillment-sync")
async def sync_wms(request: Request, window: Window):
    user = authorize(request)
    start, end = window.start.timestamp(), window.end.timestamp()
    if not 0 < end - start <= 3600 or end > datetime.now().timestamp():
        raise HTTPException(422, "请选择已结束且不超过一小时的时间范围。")
    if _lock.locked():
        raise HTTPException(409, "已有 WMS 履约同步正在执行。")
    async with _lock:
        with exclusive("hub-wms"):
            try:
                records = await wms_fulfillment.fetch(round(start * 1000), round(end * 1000) - 1, window.lane)
                if records is None:
                    raise GatewayError("WMS_FORBIDDEN", "本站尚未获得 WMS 履约单工具授权。", 403)
                result = await anyio.to_thread.run_sync(
                    lambda: apply(records, actor=user["username"], commit=window.apply)
                )
                if window.apply:
                    # Only contiguous manual imports can advance a paused automatic stream.
                    with hub_progress.store() as db:
                        db.execute("""UPDATE hub_progress SET cursor_ms=?,due=0,state='ok',success=unixepoch(),
                            attempted=unixepoch(),processed=?,duration=NULL WHERE job=? AND cursor_ms>=? AND cursor_ms<?""",
                            (round(end*1000), result["read"], "wms_"+window.lane, round(start*1000), round(end*1000)))
                return result
            except (TypeError, ValueError, KeyError, OverflowError):
                raise GatewayError("WMS_INVALID_DATA", "WMS 履约单或 SKU 明细校验未通过。") from None


def review_orders(start, end, after):
    with closing(core.duck()) as db:
        return [row[0] for row in db.execute("""
            SELECT 履约单号 FROM fct_order WHERE 状态 IS DISTINCT FROM '已取消'
            AND 已签收=0 AND 创建时间>=? AND 创建时间<? AND 履约单号>?
            ORDER BY 履约单号 LIMIT 20
        """, [wms_fulfillment.local_time(start), wms_fulfillment.local_time(end), after]).fetchall()]


def window_size(previous, base, remaining):
    # Target ~100 rows per write. Bound the interval even for quiet warehouses.
    if previous.get("state") == "failed":
        return min(remaining, 120000)
    count = previous.get("processed") or 0
    width = previous.get("span") or base
    target = width * 100 // max(1, count) if count else base * 4
    return min(remaining, 3600000, max(60000, target // 60000 * 60000))


def progress_for(job):
    return next((r for r in hub_progress.status() if r["job"] == job), {})


async def step(lane, actor, now, request=None):
    job = "wms_" + lane
    previous = progress_for(job)
    interval = INTERVAL[lane]
    end = (int(now) // 60 * 60 - 60) * 1000
    cursor = previous.get("cursor_ms") or end - interval * 1000
    if not previous.get("cursor_ms"):
        hub_progress.record(job, now, 0, cursor=cursor, state="running")
    if end <= cursor or (end - cursor < interval * 1000 and not previous.get("due")):
        return {"waiting": True}
    numbers = None
    if lane == "review":
        start = end - 7 * 86400000
        with core.ops() as db:
            db.execute("CREATE TABLE IF NOT EXISTS hub_review(id INTEGER PRIMARY KEY, last_no TEXT)")
            row = db.execute("SELECT last_no FROM hub_review WHERE id=1").fetchone()
        numbers = await anyio.to_thread.run_sync(review_orders, start, end, row[0] if row else "")
        if not numbers and row:
            numbers = await anyio.to_thread.run_sync(review_orders, start, end, "")
    else:
        # Resume at the persisted cursor even across a multi-day outage. Each
        # request still reads at most one hour including the overlap.
        behind = end - cursor
        start = cursor - 60000
        if behind > 2 * interval * 1000 or previous.get("state") == "failed":
            end = min(start + 3600000, cursor + window_size(previous, interval*1000, behind))
        else:
            end = min(end, cursor + interval * 1000)
    while True:
        try:
            records = [] if numbers == [] else await wms_fulfillment.fetch(
                start, end - 1, "created" if numbers is not None else lane, numbers)
            break
        except GatewayError as error:
            if error.code != "WMS_WINDOW_TOO_LARGE" or numbers is not None or end - cursor <= 1000:
                raise
            end = cursor + (end - cursor) // 2
            start = max(start, cursor - (end - cursor))
    if records is None:
        raise GatewayError("WMS_FORBIDDEN", "本站尚未获得 WMS 履约单工具授权。", 403)
    if request is not None:
        authorize(request)
    result = await anyio.to_thread.run_sync(lambda: apply(records, actor=actor, commit=True))
    if numbers:
        with core.ops() as db:
            db.execute("INSERT OR REPLACE INTO hub_review VALUES (1,?)", (numbers[-1],))
    remaining = max(0, int(now) // 60 * 60 - 60 - end // 1000)
    hub_progress.record(job, now, result["read"], cursor=end, due=remaining if remaining >= 60 else 0, span=end-cursor)
    return result


@router.post("/api/wms/increment/{lane}")
async def increment(request: Request, lane: Literal["created", "shipped", "signed", "review"]):
    user = authorize(request)
    if _lock.locked():
        raise HTTPException(409, "已有 WMS 履约同步正在执行。")
    async with _lock:
        with exclusive("hub-wms"):
            now = time()
            try:
                return await step(lane, user["username"], now, request)
            except Exception as error:
                failure_summary(lane, error)
                hub_progress.record("wms_" + lane, now, 0, state="failed")
                if isinstance(error, (GatewayError, HTTPException)):
                    raise
                raise GatewayError("WMS_INVALID_DATA", "增量同步失败，进度已保留。") from None

# Single incident repair. Fixed start, frozen end, independent from live checkpoints.
REPAIR_START = {"created": "2026-12-09T15:23:00+08:00",
                "shipped": "2026-12-09T15:23:00+08:00",
                "signed": "2026-12-09T15:23:00+08:00"}


@router.post("/api/wms/repair/{lane}")
async def repair(request: Request, lane: Literal["created", "shipped", "signed"]):
    user = authorize(request)
    if _lock.locked():
        raise HTTPException(409, "同步任务运行中")
    async with _lock:
        with exclusive("hub-wms"):
            now = time()
            job = "repair_" + lane
            start = int(datetime.fromisoformat(REPAIR_START[lane]).timestamp()*1000)
            stop = min(int(now//60-1)*60000, int(datetime.fromisoformat("2026-12-15T00:00:00+08:00").timestamp()*1000))
            # The existing live checkpoints already cover later changes.
            live = progress_for("wms_"+lane)
            if live.get("cursor_ms") and live["cursor_ms"] > start:
                stop = min(stop, live["cursor_ms"])
            with hub_progress.store() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS hub_wms_repair(
                    job TEXT PRIMARY KEY, start_ms INTEGER, end_ms INTEGER, checked INTEGER)""")
                db.execute("INSERT OR IGNORE INTO hub_wms_repair VALUES (?,?,?,0)", (job,start,stop))
                start, stop, checked = db.execute("SELECT start_ms,end_ms,checked FROM hub_wms_repair WHERE job=?", (job,)).fetchone()
                if start>=stop:
                    return {"done": True}
                already = db.execute("SELECT sum(checked) FROM hub_wms_repair").fetchone()[0]
                if already >= 89000:
                    raise HTTPException(409, "本次缺口已达到核对上限，请先复核进度。")
            previous = progress_for(job)
            end = start + window_size(previous, 1200000, stop-start)
            try:
                while True:
                    try:
                        records = await wms_fulfillment.fetch(start,end-1,lane)
                        break
                    except GatewayError as exc:
                        if exc.code != "WMS_WINDOW_TOO_LARGE" or end-start<=1000:
                            raise
                        end = start+(end-start)//2
                if records is None:
                    raise GatewayError("WMS_FORBIDDEN", "本站未获 WMS 查询授权。", 403)
                if already + len(records) > 89000:
                    raise HTTPException(409, "本次缺口已达到核对上限，请先复核进度。")
                authorize(request)
                result = await anyio.to_thread.run_sync(lambda: apply(records,actor=user["username"],commit=True))
                with hub_progress.store() as db:
                    db.execute("UPDATE hub_wms_repair SET start_ms=?,checked=checked+? WHERE job=?",
                               (end,result["read"],job))
                hub_progress.record(job,now,result["read"],cursor=end,due=(stop-end)//1000,span=end-start)
                return {"done":end==stop, **result}
            except Exception as exc:
                failure_summary(job, exc)
                hub_progress.record(job,now,0,cursor=start,state="failed",due=(stop-start)//1000)
                if isinstance(exc,(GatewayError,HTTPException)):
                    raise
                raise GatewayError("WMS_REPAIR_FAILED","回补中断，已保留进度。") from None


@router.post("/api/wms/today")
async def sync_today(request: Request):
    """Newest first, one bounded slice of the Beijing creation day per request."""
    user = authorize(request)
    permissions.require_module(request, ("track",))
    if _lock.locked():
        raise HTTPException(409, "已有 WMS 同步正在执行，请稍后继续")
    async with _lock:
        with exclusive("hub-wms"):
            now = time()
            local = datetime.fromtimestamp(now, wms_fulfillment.BEIJING)
            midnight = int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()*1000)
            cutoff = int(now//60 - 1)*60000
            day = local.date().isoformat()
            if cutoff <= midnight:
                raise HTTPException(409, "今日尚无完整可核对时段")
            with core.ops() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS wms_daily_check(
                    day TEXT PRIMARY KEY, high INTEGER, next_end INTEGER, low INTEGER, checked INTEGER)""")
                row = db.execute("SELECT high,next_end,low,checked FROM wms_daily_check WHERE day=?", (day,)).fetchone()
            high, end, low, checked = row if row else (cutoff, cutoff, midnight, 0)
            if end <= low:
                if cutoff <= high:
                    return {"done": True, "day": day, "checked": checked, "high": high, "fromMs": midnight}
                low, high, end = high, cutoff, cutoff
            start = max(low, end-1800000)
            while True:
                try:
                    records = await wms_fulfillment.fetch(start, end-1, "created")
                    break
                except GatewayError as error:
                    if error.code != "WMS_WINDOW_TOO_LARGE" or end-start <= 1000:
                        raise
                    start += (end-start)//2
            if records is None:
                raise GatewayError("WMS_FORBIDDEN", "站点缺少 WMS 履约单查询权限", 403)
            if checked+len(records) > 10000:
                raise HTTPException(409, "今日核对已达到单日上限，请检查进度")
            authorize(request)
            permissions.require_module(request, ("track",))
            result = await anyio.to_thread.run_sync(lambda: apply(records, actor=user["username"], commit=True))
            checked += result["read"]
            with core.ops() as db:
                db.execute("INSERT OR REPLACE INTO wms_daily_check VALUES(?,?,?,?,?)",
                           (day, high, start, low, checked))
            return {"day": day, "done": start == low, "checked": checked,
                    "fromMs": start, "high": high, **result}
