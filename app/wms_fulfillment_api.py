"""Site-authenticated access to the fixed WMS fulfillment import."""
import asyncio
from datetime import datetime
from contextlib import closing
import traceback
from time import time
from typing import Literal

import anyio
from fastapi import APIRouter, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, StrictBool

from . import hub_business, hub_fees, permissions, core, hub_progress, hub_reconcile, wms_integrity, ops_auth, wms_fulfillment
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
    user = authorize(request, write=False)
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
            "channels": overview(tasks, now), "audit": hub_reconcile.latest(),
            "integrity": wms_integrity.latest(now),
            "feeIntegrity": hub_fees.latest_integrity() if hub_business.permitted(user, "fees") else None}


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
                records = await event_window(round(start * 1000), round(end * 1000), window.lane)
                if records is None:
                    raise GatewayError("WMS_FORBIDDEN", "本站尚未获得 WMS 履约单工具授权。", 403)
                result = await anyio.to_thread.run_sync(
                    lambda: commit_window(records, user["username"], commit=window.apply)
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


REVIEW_LIMIT = 240


def review_orders(end):
    """Rotate the urgent, recent and older queues independently of event cursors."""
    with core.ops() as ops:
        ops.execute("""CREATE TABLE IF NOT EXISTS hub_review_seen(
            number TEXT PRIMARY KEY, checked INTEGER NOT NULL)""")
        ops.execute("""CREATE TABLE IF NOT EXISTS hub_review_missing(
            number TEXT PRIMARY KEY, retry_at INTEGER NOT NULL)""")
        ops.execute("DELETE FROM hub_review_missing WHERE retry_at<unixepoch()-2592000")
        blocked = [r[0] for r in ops.execute("SELECT number FROM hub_review_missing WHERE retry_at>unixepoch()")]
        seen = ops.execute("SELECT number,checked FROM hub_review_seen WHERE checked>=?", (end//1000-2592000,)).fetchall()
    stop = wms_fulfillment.local_time(end)
    with closing(core.duck()) as db:
        db.execute("""CREATE TEMP TABLE reviewed AS
            SELECT unnest(?::VARCHAR[]) n,unnest(?::BIGINT[]) checked""",
            [[r[0] for r in seen], [r[1] for r in seen]])
        rows = db.execute("""WITH candidates AS (
            SELECT o.履约单号, o.创建时间, r.checked,
                CASE WHEN o.创建时间 < ? - INTERVAL '7 days' THEN 2
                     WHEN o.状态 LIKE '%异常%' OR o.状态 IN ('取消中','预报失败')
                          OR o.创建时间<? - INTERVAL '48 hours' THEN 0
                     ELSE 1 END bucket
            FROM fct_order o LEFT JOIN reviewed r ON r.n=o.履约单号
            WHERE o.状态 IS DISTINCT FROM '已取消' AND o.已签收=0
              AND o.签出时间 IS NULL AND o.签收时间 IS NULL
              AND coalesce(o.状态,'') NOT IN ('已签出','待收货','已完成','已出库','已签收')
              AND o.创建时间>=? - INTERVAL '30 days' AND o.创建时间<?
              AND NOT EXISTS (SELECT 1 FROM unnest(?::VARCHAR[]) AS m(num) WHERE m.num=o.履约单号)
              AND (r.checked IS NULL OR r.checked<?-CASE bucket
                   WHEN 0 THEN 1800 WHEN 1 THEN 3600 ELSE 86400 END))
            SELECT bucket,履约单号,创建时间,count(*) OVER() AS eligible,
                   min(checked) OVER() AS oldest, count(*) FILTER(WHERE checked IS NULL) OVER() AS unseen, checked IS NULL AS first_pass
            FROM candidates
            ORDER BY row_number() OVER(PARTITION BY bucket ORDER BY checked NULLS FIRST,创建时间,履约单号),
                     bucket LIMIT ?""", [stop]*4 + [blocked,end//1000,REVIEW_LIMIT]).fetchall()
        # Retire missing-order retries as soon as an order ships or leaves scope.
        pending = db.execute("""SELECT o.履约单号 FROM fct_order o
            WHERE o.签出时间 IS NULL AND o.签收时间 IS NULL AND o.已签收=0
              AND coalesce(o.状态,'') NOT IN ('已取消','已签出','待收货','已完成','已出库','已签收')
              AND o.创建时间>=? - INTERVAL '30 days'
              AND o.履约单号 IN (SELECT unnest(?::VARCHAR[]))""", [stop,blocked]).fetchall() if blocked else []
    with core.ops() as ops:
        resolved = set(blocked) - {r[0] for r in pending}
        ops.executemany("DELETE FROM hub_review_missing WHERE number=?", [(n,) for n in resolved])
        ops.execute("""CREATE TABLE IF NOT EXISTS hub_review_stats(id INTEGER PRIMARY KEY,
                       eligible INTEGER, oldest INTEGER, unseen INTEGER)""")
        ops.execute("INSERT OR REPLACE INTO hub_review_stats VALUES(1,?,?,?)",
                    rows[0][3:6] if rows else (0,None,0))
    rows.sort(key=lambda r: (r[2],r[1]))
    return [rows[i:i+20] for i in range(0,len(rows),20)]


async def review_batch(end, actor, request):
    result = {"read": 0, "new": 0, "updated": 0}
    groups = await anyio.to_thread.run_sync(review_orders, end)
    if not groups:
        return result

    def ms(dt):
        return int(dt.replace(tzinfo=wms_fulfillment.BEIJING).timestamp()*1000)

    async def read(group):
        numbers = [r[1] for r in group]
        start = max(0, ms(group[0][2])-60000)
        stop = min(end-1, ms(group[-1][2])+60000)
        records = await wms_fulfillment.fetch(start, stop, "created", numbers, partial_review=True)
        if records is None:
            raise GatewayError("WMS_FORBIDDEN", "未获 WMS 查询授权。", 403)
        return numbers, records

    # Never hold the live increment lock during upstream calls. Commit at most
    # 120 records per transaction, and only advance successfully read groups.
    for offset in range(0, len(groups), 6):
        requested, records = set(), []
        for pair in range(offset, min(offset+6,len(groups)), 2):
            answers = await asyncio.gather(*(read(g) for g in groups[pair:pair+2]))
            for numbers, page in answers:
                requested.update(numbers)
                records.extend(page)
        if request is not None:
            authorize(request)
        batch = await anyio.to_thread.run_sync(lambda: commit_window(records, actor))
        with core.ops() as db:
            returned = {r["performOrderNo"] for r in records}
            missing = requested - returned
            db.executemany("INSERT OR REPLACE INTO hub_review_seen VALUES (?,unixepoch())", [(n,) for n in returned])
            db.executemany("DELETE FROM hub_review_missing WHERE number=?", [(n,) for n in returned])
            db.executemany("INSERT OR REPLACE INTO hub_review_missing VALUES (?,unixepoch()+21600)",
                           [(n,) for n in missing])
            db.execute("DELETE FROM hub_review_seen WHERE checked<unixepoch()-2592000")
        for key in result:
            result[key] += batch[key]
    result["remaining"] = max(0, groups[0][0][3] - sum(map(len, groups)))
    result["unseen"] = max(0, groups[0][0][5] - sum(r[6] for group in groups for r in group))
    return result


def commit_window(records, actor, *, commit=True):
    # Validate every chunk before writing. On interruption the unchanged event
    # cursor causes replay, and the importer only merges changed order keys.
    if len(records)<=wms_fulfillment.MAX_ORDERS and sum(len(r["performDetails"]) for r in records)<=wms_fulfillment.MAX_ITEMS:
        return apply(records, actor=actor, commit=commit)
    from deploy.import_wms_fulfillment import item_rows
    chunks, chunk, size = [], [], 0
    for record in records:
        count = len(record["performDetails"])
        if chunk and (len(chunk)>=200 or size+count>wms_fulfillment.MAX_ITEMS):
            chunks.append(chunk)
            chunk, size = [], 0
        chunk.append(record)
        size += count
    chunks.append(chunk)
    for part in chunks:
        item_rows(part)
    totals = dict(read=0, new=0, updated=0, verified=0)
    names = 0
    for part in chunks:
        result = apply(part, actor=actor, commit=commit)
        for key in totals:
            totals[key] += result[key]
        names += result.get("recipients", 0)
    return {**totals, "recipients": names, "committed": bool(totals["verified"] or names)}


async def event_window(start, end, lane):
    try:
        return await wms_fulfillment.fetch(start, end-1, lane, None)
    except GatewayError as exc:
        if exc.code != "WMS_WINDOW_TOO_LARGE" or end-start>120000:
            raise
        return await wms_fulfillment.fetch(start, end-1, lane, dense=True)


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
        # On first use cover today's creations, even when no order has shipped.
        if lane == "created":
            midnight = end - (end + 8 * 3600000) % 86400000
            cursor = min(cursor, midnight)
        hub_progress.record(job, now, 0, cursor=cursor, state="running")
    if lane == "review" and previous.get("due"):
        interval = 60
    if end <= cursor or (end - cursor < interval * 1000 and not previous.get("due")):
        return {"waiting": True}
    if lane == "review":
        result = await review_batch(end, actor, request)
        hub_progress.record(job, now, result["read"], cursor=end, due=result.get("remaining",0))
        return result
    else:
        # Resume at the persisted cursor even across a multi-day outage. Each
        # request still reads at most one hour including the overlap.
        behind = end - cursor
        start = cursor - (120000 if lane == "created" else 60000)
        if behind > 2 * interval * 1000 or previous.get("state") == "failed":
            end = min(start + 3600000, cursor + window_size(previous, interval*1000, behind))
        else:
            end = min(end, cursor + interval * 1000)
    while True:
        try:
            records = await event_window(start,end,lane)
            break
        except GatewayError as error:
            if error.code not in ("WMS_WINDOW_TOO_LARGE","WMS_CHANGED") or end - cursor <= 1000:
                raise
            end = cursor + (end - cursor) // 2
            start = max(start, cursor - (end - cursor))
    if records is None:
        raise GatewayError("WMS_FORBIDDEN", "本站尚未获得 WMS 履约单工具授权。", 403)
    if request is not None:
        authorize(request)
    result = await anyio.to_thread.run_sync(commit_window, records, actor)
    remaining = max(0, int(now) // 60 * 60 - 60 - end // 1000)
    hub_progress.record(job, now, result["read"], cursor=end, due=remaining if remaining >= 60 else 0, span=end-cursor)
    return result


@router.post("/api/wms/increment/{lane}")
async def increment(request: Request, lane: Literal["created", "shipped", "signed", "review"]):
    user = authorize(request)
    if _lock.locked():
        raise HTTPException(409, "已有 WMS 履约同步正在执行。")
    async with _lock:
        with exclusive("hub-wms-review" if lane == "review" else "hub-wms"):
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
                        records = await event_window(start,end,lane)
                        break
                    except GatewayError as exc:
                        if exc.code not in ("WMS_WINDOW_TOO_LARGE","WMS_CHANGED") or end-start<=1000:
                            raise
                        end = start+(end-start)//2
                if records is None:
                    raise GatewayError("WMS_FORBIDDEN", "本站未获 WMS 查询授权。", 403)
                if already + len(records) > 89000:
                    raise HTTPException(409, "本次缺口已达到核对上限，请先复核进度。")
                authorize(request)
                result = await anyio.to_thread.run_sync(commit_window, records, user["username"])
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
                    records = await event_window(start,end,"created")
                    break
                except GatewayError as error:
                    if error.code not in ("WMS_WINDOW_TOO_LARGE","WMS_CHANGED") or end-start <= 1000:
                        raise
                    start += (end-start)//2
            if records is None:
                raise GatewayError("WMS_FORBIDDEN", "站点缺少 WMS 履约单查询权限", 403)
            if checked+len(records) > 30000:
                raise HTTPException(409, "今日核对已达到单日上限，请检查进度")
            authorize(request)
            permissions.require_module(request, ("track",))
            result = await anyio.to_thread.run_sync(commit_window, records, user["username"])
            checked += result["read"]
            with core.ops() as db:
                db.execute("INSERT OR REPLACE INTO wms_daily_check VALUES(?,?,?,?,?)",
                           (day, high, start, low, checked))
            return {"day": day, "done": start == low, "checked": checked,
                    "fromMs": start, "high": high, **result}
