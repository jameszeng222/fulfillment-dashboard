"""应用入口：uvicorn app.main:app --reload"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from html import escape
import logging
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import cloud_login, cloud_sharing, complaints, core, hub_business, permissions, fee_initial, fee_snapshot, fulfillment_costs, ops_auth, ops_assistant, report_snapshots, tracking_full, winit, winit_analysis, winit_sync, yunexpress
from . import billing_worker, hub_fees
from .ops_gateway import GatewayError
from .carrier_import_api import router as carrier_import_router
from .wms_fulfillment_api import router as wms_fulfillment_router


def report_gate(key):
    def gate(request: Request):
        if core.managed_hub_site():
            path = request.scope["route"].path
            if path == "/api/winit/fee-analysis":
                hub_business.require_role(request, "fees")
            elif path == "/api/winit/orders/{order_no}/fees":
                hub_business.require_role(request, "fees")
                permissions.require_module(request, ("track",))
            else:
                hub_business.require_role(request, key)
    return gate


def tracked(dispatch):
    """Keep full source-side snapshot builders off the continuously updated hub."""
    if core.managed_hub_site() and dispatch in (
        fee_snapshot.maintain, fee_initial.maintain, report_snapshots.maintain
    ):
        # WMS writes invalidate the full database copy while it is still being built.
        # SKU and trajectory requests already compute and cache by exact revision.
        # The separate hub billing worker still refreshes the fee overview.
        return False
    if dispatch is tracking_full.dispatch:
        return True
    if dispatch.__module__.endswith("winit_sync") or dispatch.__module__.endswith("yunexpress"):
        return False
    return True
from . import logistics_agent
from .api import router
from .pages_api import router as pages_router
from .tracking_sync import router as tracking_sync_router
from .trajectory_rules import router as trajectory_rules_router

ROOT = Path(__file__).resolve().parent.parent
TPL = ROOT / "templates"
STATIC = ROOT / "static"

@asynccontextmanager
async def lifespan(_app):
    await asyncio.to_thread(winit.init_store)
    await asyncio.to_thread(winit.warm_age_daily)
    hub = core.managed_hub_site()
    workers = [asyncio.create_task(hub_fees.maintain())] if hub else []
    if hub:
        billing_worker.start()
    try:
        for dispatch in (tracking_full.dispatch, fee_snapshot.maintain, fee_initial.maintain, report_snapshots.maintain):
            if tracked(dispatch):
                workers.append(asyncio.create_task(dispatch()))
        yield
    finally:
        if hub:
            billing_worker.stop()
        for worker in workers:
            worker.cancel()
        for worker in workers:
            with suppress(asyncio.CancelledError):
                await worker


app = FastAPI(title="HT履约及海外仓管理平台", version="0.2.0", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)


def protect_site_mutations(request: Request):
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path != "/api/login":
        ops_auth.require_csrf(request)


app.include_router(router, dependencies=[Depends(protect_site_mutations), Depends(permissions.module_gate)])
app.include_router(pages_router, dependencies=[Depends(protect_site_mutations), Depends(permissions.module_gate)])
app.include_router(trajectory_rules_router, dependencies=[Depends(protect_site_mutations), Depends(permissions.module_gate)])
app.include_router(tracking_sync_router, dependencies=[Depends(permissions.module_gate)])
app.include_router(winit.router, dependencies=[Depends(report_gate('inventory'))])
app.include_router(fulfillment_costs.router, dependencies=[Depends(report_gate('fees'))])
app.include_router(complaints.router, dependencies=[Depends(report_gate('complaints'))])

app.include_router(ops_auth.router)
app.include_router(ops_assistant.router)
app.include_router(logistics_agent.router)
app.include_router(permissions.router)
app.include_router(carrier_import_router)
app.include_router(wms_fulfillment_router, dependencies=[Depends(permissions.module_gate)])
app.include_router(cloud_login.router)
app.include_router(cloud_sharing.router)
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


@app.exception_handler(GatewayError)
def ops_error(request: Request, error: GatewayError):
    return ops_assistant.error_response(error)


def _page(name: str) -> FileResponse:
    return FileResponse(TPL / name, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})


def sign_in(request: Request, target: str):
    if core.managed_hub_site():
        return ops_auth.start_login(request, target)
    if target == "/":
        return RedirectResponse("/login", status_code=302)
    return ops_auth.redirect("/login?" + urlencode({"next": target}))


@app.get("/login")
def login_page(request: Request):
    target = ops_auth.next_path(request.query_params.get("next"))
    if core.open_test_enabled():
        return ops_auth.redirect(target)
    error = ops_auth.ERRORS.get(request.query_params.get("error"), "")
    hub = core.managed_hub_site()
    signed_out = hub and request.query_params.get("signed_out") == "1"
    if not error and core.current_user(request):
        return ops_auth.redirect(target)
    button = ""
    if ops_auth.enabled():
        if hub and not error and not signed_out:
            return ops_auth.start_login(request, target)
        link = "/ops/auth/login?" + urlencode({"next": target})
        button = f'<a class="btn" style="display:block;text-align:center" href="{escape(link, quote=True)}">使用智能中枢登录</a>'
    elif hub or (not ops_auth.local_login_enabled() and not cloud_login.enabled()):
        error = error or ops_auth.ERRORS["unavailable"]
    if signed_out and not error:
        error = "已退出本站。"
    if core.public_preview_enabled():
        access = '<p><a href="/">进入只读预览</a></p>'
    else:
        access = '<p>请打开管理员发给你的邀请链接。本机管理员可使用桌面免密码入口。</p>' if cloud_login.enabled() else ""
    html = (TPL / "login.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("<!--OPS_LOGIN-->", button)
                        .replace("<!--LOGIN_MESSAGE-->", escape(error))
                        .replace("<!--CLOUD_LOGIN-->", access)
                        .replace("<!--INVITE_STATE-->", "false" if core.public_preview_enabled() else "true")
                        .replace("<!--LOCAL_LOGIN_STATE-->", "" if ops_auth.local_login_enabled() else "hidden"),
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not core.public_preview_enabled() and not core.current_user(request):
        return sign_in(request, "/")
    return _page("app.html")


@app.get("/sharing")
def sharing_page(request: Request):
    if core.public_preview_enabled():
        raise HTTPException(404, "邀请功能尚未启用")
    if not core.current_user(request):
        return ops_auth.redirect("/login")
    cloud_sharing.require_sharing(request)
    return _page("sharing.html")


@app.get("/my-access", response_class=HTMLResponse)
@app.get("/permissions", response_class=HTMLResponse)
def permission_page(request: Request):
    try:
        permissions.require_page_access(request, admin=request.url.path == "/permissions")
    except HTTPException as error:
        if error.status_code == 401:
            return sign_in(request, request.url.path)
        raise
    return FileResponse(TPL / "permissions.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.get("/assistant.html")
def assistant_page(request: Request):
    user = core.current_user(request)
    if not user:
        return sign_in(request, "/assistant.html")
    if not ops_assistant.can_use(user):
        raise HTTPException(403, "当前角色没有使用智能助手的权限")
    html = (ROOT / "public" / "assistant.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("<body>", '<body data-fulfillment-ops="true">', 1),
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


class HideCallbackQuery(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, version, status = record.args
            if isinstance(path, str) and path.partition("?")[0] == ops_auth.CALLBACK_PATH:
                record.args = client, method, ops_auth.CALLBACK_PATH, version, status
        return True



@app.get("/favicon.ico")
def favicon():
    return HTMLResponse(status_code=204)


def _startup():
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, HideCallbackQuery) for item in access.filters):
        access.addFilter(HideCallbackQuery())
    if not core.OPS_DB.exists():
        print("[warn] ops.db 不存在，先运行: python init_ops.py")
    elif core.DUCK_DB.exists():
        from alerts import migrate_alert_history, migrate_alert_order_fields
        migrate_alert_order_fields()
        migrate_alert_history()
    print(f"事实层: {core.DUCK_DB}")
    print(f"操作层: {core.OPS_DB}")
