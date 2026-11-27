"""Manage business roles for this site's existing hub accounts only."""
import secrets
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import core, ops_auth

router = APIRouter(prefix="/api/permissions")
Role = Literal["admin", "logistics", "cs", "viewer"]
AccountId = Annotated[int, Path(ge=1, le=2**63 - 1)]
SEARCH_LIMIT = 20
ROLE_LABELS = {**{key: item["label"] for key, item in core.ROLES.items()}, "admin": "本站管理员"}


def hub_mode():
    return core.setting("FULFILLMENT_HUB_SITE").lower() == "true"


def bound_to_hub(db, username):
    return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='ops_oauth_identity'").fetchone() and
                db.execute("SELECT 1 FROM ops_oauth_identity WHERE provider=? AND username=?",
                           (ops_auth.provider_key(), username)).fetchone())


def has_access_link(user):
    if not hub_mode() or user.get("preview") or user.get("openTest"):
        return False
    with core.ops() as db:
        return bound_to_hub(db, user["username"])


def site_account(request, db, *, admin=False):
    if not hub_mode():
        raise HTTPException(404, "权限管理仅用于中枢站点")
    if core.open_test_enabled():
        raise HTTPException(403, "开放测试账号不能管理权限")
    sid = request.cookies.get(core.SESSION_COOKIE)
    if not sid:
        raise HTTPException(401, "未登录或会话已过期")
    account = db.execute("""
        SELECT u.id, u.username, u.display_name, u.role
        FROM sessions s JOIN users u ON u.username=s.username
        WHERE s.sid=? AND u.active=1 AND julianday(s.expires_at)>julianday('now')
    """, (sid,)).fetchone()
    if not account or not core.allowed_online_account(account["username"]):
        raise HTTPException(401, "未登录或会话已过期")
    if admin and account["role"] != "admin":
        raise HTTPException(403, "只有本站管理员可以管理角色")
    if not bound_to_hub(db, account["username"]):
        raise HTTPException(403, "只有已绑定中枢的站内账号可以访问此功能")
    return account


def require_page_access(request, *, admin=False):
    with core.ops() as db:
        site_account(request, db, admin=admin)


def account_summary(row, actor):
    return {"id": str(row["id"]), "display_name": row["display_name"] or "未设置显示名",
            "role": row["role"], "self": row["id"] == actor["id"]}


def require_csrf(request):
    ops_auth.require_same_origin(request)
    supplied = request.headers.get("x-csrf-token", "")
    expected = core.csrf_token(request.cookies[core.SESSION_COOKIE])
    if not supplied.isascii() or not secrets.compare_digest(supplied, expected):
        raise HTTPException(403, "安全校验失败，请刷新页面后重试")


class SearchIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=120)


class RoleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Role
    expected_role: Role


@router.get("/me")
def my_access(request: Request, response: Response):
    with core.ops() as db:
        actor = site_account(request, db)
    response.headers["Cache-Control"] = "no-store"
    admin = actor["role"] == "admin"
    return {"account": account_summary(actor, actor), "can_manage": admin,
            "roles": ROLE_LABELS,
            **({"csrf": core.csrf_token(request.cookies[core.SESSION_COOKIE])} if admin else {})}


@router.post("/accounts/search")
def search_accounts(body: SearchIn, request: Request, response: Response):
    with core.ops() as db:
        actor = site_account(request, db, admin=True)
        require_csrf(request)
        query = body.query
        if query.startswith("#"):
            number = query[1:]
            if not number.isascii() or not number.isdecimal() or len(number) > 19 or not 0 < int(number) < 2**63:
                raise HTTPException(422, "请输入正确的本站账号编号，例如 #123")
            where, key = "u.id=?", int(number)
        else:
            where, key = "u.display_name=? COLLATE NOCASE", query
        rows = db.execute(f"""
            SELECT u.id, u.username, u.display_name, u.role
            FROM ops_oauth_identity i JOIN users u ON i.username=u.username
            WHERE i.provider=? AND u.active=1 AND {where}
            ORDER BY u.id LIMIT ?
        """, (ops_auth.provider_key(), key, SEARCH_LIMIT + 1)).fetchall()
    response.headers["Cache-Control"] = "no-store"
    return {"items": [account_summary(row, actor) for row in rows[:SEARCH_LIMIT]
                      if core.allowed_online_account(row["username"])], "refine": len(rows) > SEARCH_LIMIT}


@router.put("/accounts/{account_id}/role")
def change_role(account_id: AccountId, body: RoleIn, request: Request, response: Response):
    with core.ops() as db:
        # Recheck the actor inside the write lock. Since an eligible admin cannot
        # change their own role, concurrent demotions cannot remove the last admin.
        db.execute("BEGIN IMMEDIATE")
        actor = site_account(request, db, admin=True)
        require_csrf(request)
        target = db.execute("""
            SELECT u.id, u.username, u.display_name, u.role
            FROM users u JOIN ops_oauth_identity i ON i.username=u.username
            WHERE u.id=? AND i.provider=? AND u.active=1
        """, (account_id, ops_auth.provider_key())).fetchone()
        if not target or not core.allowed_online_account(target["username"]):
            raise HTTPException(404, "未找到可管理的站内账号")
        if actor["id"] == target["id"]:
            raise HTTPException(409, "不能修改自己的角色，请由另一位管理员操作")
        if target["role"] != body.expected_role:
            raise HTTPException(409, "角色已变化，请重新查询后再试")
        if target["role"] != body.role:
            db.execute("UPDATE users SET role=? WHERE id=?", (body.role, target["id"]))
            core.audit(actor["username"], "site_role_changed", target["username"],
                       {"from": target["role"], "to": body.role}, connection=db)
    response.headers["Cache-Control"] = "no-store"
    return {"account": {**account_summary(target, actor), "role": body.role}}
