"""Look behind live WMS cursors for late creation, dispatch and signature events."""
from contextlib import closing
from time import time

import anyio

from . import core, wms_fulfillment as wms
from .ops_gateway import GatewayError

HOUR = 3600000
FIELDS = {"created": "创建时间", "shipped": "签出时间", "signed": "签收时间"}


def choose(end):
    # Only fully elapsed hours. Never move a live checkpoint during a repair.
    latest = end // HOUR * HOUR
    with core.ops() as ops:
        ops.execute("""CREATE TABLE IF NOT EXISTS hub_wms_late(
            lane TEXT, start_ms INTEGER, cursor_ms INTEGER, checked INTEGER,
            gap INTEGER, PRIMARY KEY(lane,start_ms))""")
        ops.execute("DELETE FROM hub_wms_late WHERE start_ms<?", (latest-96*HOUR,))
        rows = {(r[0],r[1]): (r[2],r[3]) for r in ops.execute(
            "SELECT lane,start_ms,cursor_ms,checked FROM hub_wms_late")}
        live = dict(ops.execute("SELECT job,cursor_ms FROM hub_progress"))
    choices = []
    for i in range(1,73):
        start = latest - i*HOUR
        for lane in FIELDS:
            if (live.get("wms_"+lane) or 0) < start+HOUR:
                continue
            cursor, checked = rows.get((lane,start), (start,0))
            # Interrupted hours take priority. Within the same rank prefer
            # never-checked or least recently checked intervals.
            partial = start < cursor < start+HOUR
            choices.append((not partial,checked,-start,lane,cursor if partial else start))
    if not choices:
        return None
    _,_,negative,lane,cursor = min(choices)
    return lane,-negative,cursor


def count(lane, first, stop):
    field = FIELDS[lane]
    with closing(core.duck()) as db:
        return db.execute(f"SELECT count(*) FROM fct_order WHERE {field}>=? AND {field}<?",
                          [wms.local_time(first), wms.local_time(stop)]).fetchone()[0]


async def reconcile(end, actor, read, commit):
    chosen = choose(end)
    if not chosen:
        return {"read": 0, "more": False}
    lane, first, cursor = chosen
    stop = first + HOUR
    expected = await wms.fetch(first, stop-1, lane, count_only=True)
    if expected is None:
        raise GatewayError("WMS_FORBIDDEN", "未获 WMS 查询授权。", 403)
    local = await anyio.to_thread.run_sync(count, lane, first, stop)
    processed = 0
    if expected > local:
        # One bounded slice per turn, yielding to the live lanes between slices.
        while True:
            try:
                records = await read(cursor, stop, lane)
                break
            except GatewayError as exc:
                if exc.code not in ("WMS_WINDOW_TOO_LARGE", "WMS_CHANGED") or stop-cursor <= 1000:
                    raise
                stop = cursor + (stop-cursor)//2
        if records is None:
            raise GatewayError("WMS_FORBIDDEN", "未获 WMS 查询授权。", 403)
        if records:
            result = await anyio.to_thread.run_sync(commit, records, actor)
            processed = result["read"]
        local = await anyio.to_thread.run_sync(count, lane, first, first+HOUR)
    if local >= expected:
        stop = first + HOUR
    with core.ops() as ops:
        ops.execute("INSERT OR REPLACE INTO hub_wms_late VALUES(?,?,?,?,?)",
                    (lane, first, stop, int(time()), expected-local))
    return {"read": processed, "more": stop < first+HOUR}
