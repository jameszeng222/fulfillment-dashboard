"""Site-authenticated access to the fixed WMS fulfillment import."""
from datetime import datetime

import anyio
from fastapi import APIRouter, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, StrictBool

from . import core, ops_auth, wms_fulfillment
from .ops_gateway import GatewayError
from deploy.import_wms_fulfillment import apply

router = APIRouter()
_lock = anyio.Lock()


class Window(BaseModel):
    start: AwareDatetime
    end: AwareDatetime
    apply: StrictBool = False


@router.post("/api/wms/fulfillment-sync")
async def sync_wms(request: Request, window: Window):
    if not core.managed_hub_site():
        raise HTTPException(404)
    user = core.require_capability(request, "sync")
    if user.get("openTest") or user.get("preview"):
        raise HTTPException(403, "请用有同步权限的站点账号登录。")
    ops_auth.require_csrf(request, strict=True)
    start, end = window.start.timestamp(), window.end.timestamp()
    if not 0 < end - start <= 3600 or end > datetime.now().timestamp():
        raise HTTPException(422, "请选择已结束且不超过一小时的时间范围。")
    if _lock.locked():
        raise HTTPException(409, "已有 WMS 履约同步正在执行。")
    async with _lock:
        records = await wms_fulfillment.fetch(round(start * 1000), round(end * 1000) - 1)
        if records is None:
            raise GatewayError("WMS_FORBIDDEN", "本站尚未获得 WMS 履约单工具授权。", 403)
        try:
            return await anyio.to_thread.run_sync(
                lambda: apply(records, actor=user["username"], commit=window.apply)
            )
        except (TypeError, ValueError, OverflowError):
            raise GatewayError("WMS_INVALID_DATA", "WMS 履约单或 SKU 明细校验未通过。") from None
