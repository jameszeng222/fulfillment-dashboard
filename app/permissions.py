"""Manage business roles for this site's existing hub accounts only."""
import json
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import core, ops_auth, hub_business

router = APIRouter(prefix="/api/permissions")
Role = Literal["admin", "logistics", "cs", "viewer"]
AccountId = Annotated[int, Path(ge=1, le=2**63 - 1)]
SEARCH_LIMIT = 20
ROLE_LABELS = {key: item["label"] for key, item in core.ROLES.items()}


def has_access_link(user):
    # current_user has already verified the account's hub binding in managed mode.
    return core.managed_hub_site() and not user.get("preview") and not user.get("openTest")


def site_account(request, db, *, admin=False):
    if not core.managed_hub_site():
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
    if admin and not core.can(account, "manage_permissions"):
        raise HTTPException(403, "只有本站管理员可以管理角色")
    if not ops_auth.bound_to_hub(db, account["username"]):
        raise HTTPException(403, "只有已绑定中枢的站内账号可以访问此功能")
    return account


def require_page_access(request, *, admin=False):
    with core.ops() as db:
        site_account(request, db, admin=admin)


def account_summary(row, actor):
    return {"id": str(row["id"]), "display_name": row["display_name"] or "未设置显示名",
            "role": row["role"], "self": row["id"] == actor["id"]}


class SearchIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=120)


class RoleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Role
    expected_role: Role


ROLE_LABELS["admin"] = "管理员"
MODULES = {"dash": "数据总览", "track": "轨迹监控与订单详情", "channels": "渠道时效",
           "us": "区域分析", "sku": "拆单分析", "inventory": "库存与库龄",
           "fees": "履约费用", "complaints": "客诉分析", "rules": "数据与规则"}
ACTIONS = {"edit": "处理预警、添加备注", "archive": "归档预警", "export": "按筛选条件导出",
           "configure": "维护规则和渠道配置", "sync": "同步数据"}
RIGHTS = {**MODULES, **ACTIONS}


def policy(db, role):
    if role not in ROLE_LABELS:
        return [], 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_role_policy'").fetchone():
        row = db.execute("SELECT rights, revision FROM site_role_policy WHERE role=?", (role,)).fetchone()
        if row:
            return json.loads(row[0]), row[1]
    default = [k for k in MODULES if k not in hub_business.ACCESS or role in hub_business.ACCESS[k]]
    return default + [k for k in ACTIONS if k in core.ROLES[role]["capabilities"]], 0


# First route component after /api/ and optional /exports/. Shared channel
# settings are needed by both overview and channel reports.
ROUTES = {
    "overview": ("dash",), "stats": ("dash",), "channel-groups": ("dash", "channels", "rules"),
    "orders": ("track",), "track": ("track",), "track-analysis": ("track",),
    "alerts": ("track",), "activity": ("track",), "channel-track-exceptions": ("track",),
    "channels": ("channels",), "channel-trends": ("channels",), "channel-members": ("channels",),
    "channel-track-attainment": ("channels",), "sku-analysis": ("sku",),
    "regional-analysis": ("us",), "us-analysis": ("us",), "rules": ("rules",),
    "health": ("rules",), "channel-track-rules": ("track", "rules"),
    "17track": ("rules",), "wms": ("rules",),
}


def module_gate(request: Request):
    if not core.managed_hub_site():
        return
    path = request.scope["route"].path.removeprefix("/api/").removeprefix("exports/")
    key = "channel-groups" if path == "overview/channel-groups" else path.split("/")[0]
    required = ROUTES.get(key)
    if required:
        require_module(request, required)


def require_module(request, required):
    user = core.require_reader(request)
    if "rights" in user and not set(required).intersection(user["rights"]):
        raise HTTPException(403, "当前角色未开通此模块")


def access_summary(db, actor):
    admin = core.can(actor, "manage_permissions")
    role = actor["role"]
    enabled, _ = policy(db, role)
    result = {"account": account_summary(actor, actor), "can_manage": admin,
              "roles": ROLE_LABELS if admin else {role: ROLE_LABELS.get(role, "未知角色")},
              "modules": [v for k, v in MODULES.items() if k in enabled],
              "actions": [v for k, v in ACTIONS.items() if k in enabled]}
    if admin:
        result["actions"].append("管理账号与角色权限")
        result["fields"] = {"可见模块": MODULES, "操作权限": ACTIONS}
        result["matrix"] = {key: dict(zip(("rights", "revision"), policy(db, key))) for key in ROLE_LABELS}
    return result


@router.get("/me")
def my_access(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    with core.ops() as db:
        db.execute("BEGIN")
        result = access_summary(db, site_account(request, db))
        if has_requests(db):
            rows = db.execute("""SELECT id,reason,created,status,note,decided FROM site_access_requests
                                 WHERE user_id=? ORDER BY id DESC LIMIT 5""", (result["account"]["id"],))
            result["requests"] = [dict(row) for row in rows]
    if result["can_manage"] or result["account"]["role"] == "viewer":
        result["csrf"] = core.csrf_token(request.cookies[core.SESSION_COOKIE])
    return result


class PolicyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rights: list[str] = Field(max_length=len(RIGHTS))
    revision: int = Field(ge=0, strict=True)


@router.put("/matrix")
def update_matrix(body: dict[str, PolicyIn], request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    with core.ops() as db:
        db.execute("BEGIN IMMEDIATE")
        actor = site_account(request, db, admin=True)
        ops_auth.require_csrf(request, strict=True)
        if not body or body.keys() - ROLE_LABELS.keys():
            raise HTTPException(422, "请选择有效角色")
        db.execute("""CREATE TABLE IF NOT EXISTS site_role_policy(
                   role TEXT PRIMARY KEY, rights TEXT NOT NULL, revision INTEGER NOT NULL)""")
        for role, item in body.items():
            keys = set(item.rights)
            if keys - RIGHTS.keys() or len(keys) != len(item.rights):
                raise HTTPException(422, "存在未知或重复权限")
            if "archive" in keys and "edit" not in keys:
                raise HTTPException(422, "归档预警需要同时开通处理预警")
            old, version = policy(db, role)
            if version != item.revision:
                raise HTTPException(409, "权限已被其他管理员修改，请刷新页面后重新调整")
            if keys == set(old):
                continue
            db.execute("INSERT OR REPLACE INTO site_role_policy VALUES(?,?,?)",
                       (role, json.dumps(sorted(keys)), version + 1))
            core.audit(actor["username"], "site_policy_changed", role,
                       {"from": old, "to": sorted(keys)}, connection=db)
        return access_summary(db, actor)


@router.get("/assignments")
def assignments(request: Request, response: Response, mine: bool = False, history: bool = False,
                page: int = Query(1, ge=1, le=100000)):
    """List explicit role changes only. Resolve current grants independently of the audit event."""
    response.headers["Cache-Control"] = "private, no-store"
    size = 10
    with core.ops() as db:
        db.execute("BEGIN")
        actor = site_account(request, db, admin=True)
        rows = db.execute("""
            WITH events AS (
                SELECT id, target, actor, ts, detail,
                       row_number() OVER (PARTITION BY target ORDER BY id DESC) AS pos
                FROM audit_log WHERE action='site_role_changed' AND (?=0 OR actor=?)
            )
            SELECT u.id, u.username, u.display_name, u.role, u.active, e.ts, e.detail,
                   a.display_name AS operator, a.id AS operator_id
            FROM events e JOIN users u ON u.username=e.target
            LEFT JOIN users a ON a.username=e.actor
            WHERE (?=1 OR e.pos=1) AND EXISTS (
                SELECT 1 FROM ops_oauth_identity i WHERE i.provider=? AND i.username=u.username
            )
            ORDER BY e.id DESC LIMIT ? OFFSET ?
        """, (mine, actor["username"], history, ops_auth.provider_key(), size+1, (page-1)*size)).fetchall()
        items = []
        grants = {}
        for row in rows[:size]:
            role = row["role"]
            active = bool(row["active"]) and core.allowed_online_account(row["username"])
            if role not in grants:
                grants[role] = policy(db, role)[0]
            enabled = grants[role] if active else []
            try:
                change = json.loads(row["detail"])
            except (ValueError, TypeError):
                change = {}
            def label(key):
                value = change.get(key) if isinstance(change, dict) else None
                return ROLE_LABELS.get(value, "未知") if isinstance(value, str) else "未知"
            actions = [v for k, v in ACTIONS.items() if k in enabled]
            if active and role == "admin":
                actions.append("管理账号与角色权限")
            items.append({**account_summary(row, actor), "active": active,
                          "modules": [v for k, v in MODULES.items() if k in enabled],
                          "actions": actions, "at": row["ts"], "before": label("from"),
                          "after": label("to"), "operator": row["operator"] or "未设置显示名",
                          "operator_id": str(row["operator_id"]) if row["operator_id"] else None})
    return {"items": items, "more": len(rows) > size}


@router.post("/accounts/search")
def search_accounts(body: SearchIn, request: Request, response: Response):
    with core.ops() as db:
        actor = site_account(request, db, admin=True)
        ops_auth.require_csrf(request, strict=True)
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
        ops_auth.require_csrf(request, strict=True)
        target = assign_role(db, actor, account_id, body)
        if target["role"] != body.role and has_requests(db):
            db.execute("""UPDATE site_access_requests SET status='closed', decided=?, reviewer=?,
                          note='管理员已另行调整角色，请查看当前权限。'
                          WHERE user_id=? AND status='pending'""", (core.now_iso(), actor["id"], account_id))
    response.headers["Cache-Control"] = "no-store"
    return {"account": {**account_summary(target, actor), "role": body.role}}


def assign_role(db, actor, account_id, body):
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
    return target


def has_requests(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='site_access_requests'").fetchone()


class Application(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=500)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["approve", "reject"]
    role: Literal["cs", "logistics"] | None = None
    revision: int | None = Field(default=None, strict=True, ge=0)
    note: str = Field(default="", max_length=300)


@router.post("/requests")
def apply_for_access(body: Application, request: Request):
    with core.ops() as db:
        db.execute("BEGIN IMMEDIATE")
        user = site_account(request, db)
        ops_auth.require_csrf(request, strict=True)
        if user["role"] != "viewer":
            raise HTTPException(403, "当前仅只读账号可申请权限")
        db.execute("""CREATE TABLE IF NOT EXISTS site_access_requests(
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
            reason TEXT NOT NULL, created TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            reviewer INTEGER, decided TEXT, note TEXT, granted_role TEXT)""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_pending_access_request
                      ON site_access_requests(user_id) WHERE status='pending'""")
        if db.execute("SELECT 1 FROM site_access_requests WHERE user_id=? AND status='pending'",
                      (user["id"],)).fetchone():
            raise HTTPException(409, "已有申请待审批，请勿重复提交")
        rid = db.execute("INSERT INTO site_access_requests(user_id,reason,created) VALUES(?,?,?)",
                         (user["id"], body.reason, core.now_iso())).lastrowid
        core.audit(user["username"], "site_access_requested", str(rid), connection=db)
    return {"id": rid, "status": "pending"}


@router.get("/requests")
def pending_requests(request: Request, response: Response, page: int = Query(1, ge=1, le=100000)):
    response.headers["Cache-Control"] = "private, no-store"
    with core.ops() as db:
        db.execute("BEGIN")
        site_account(request, db, admin=True)
        if not has_requests(db):
            return {"items": [], "total": 0}
        total = db.execute("SELECT count(*) FROM site_access_requests WHERE status='pending'").fetchone()[0]
        rows = db.execute("""SELECT r.id,r.user_id,r.created,r.reason,u.display_name
                             FROM site_access_requests r JOIN users u ON u.id=r.user_id
                             WHERE r.status='pending' ORDER BY r.id LIMIT 10 OFFSET ?""", ((page-1)*10,))
        return {"items": [dict(row) for row in rows], "total": total}


@router.put("/requests/{request_id}")
def review_request(request_id: AccountId, body: Decision, request: Request):
    with core.ops() as db:
        db.execute("BEGIN IMMEDIATE")
        actor = site_account(request, db, admin=True)
        ops_auth.require_csrf(request, strict=True)
        item = has_requests(db) and db.execute("SELECT user_id,status FROM site_access_requests WHERE id=?",
                                              (request_id,)).fetchone()
        if not item or item["status"] != "pending":
            raise HTTPException(409, "申请已处理或不存在，请刷新列表")
        if item["user_id"] == actor["id"]:
            raise HTTPException(403, "不能审批自己的申请")
        if body.decision == "approve":
            if not body.role:
                raise HTTPException(422, "请指定业务角色")
            if body.revision != policy(db, body.role)[1]:
                raise HTTPException(409, "角色权限已变化，请刷新页面后重新确认")
            assign_role(db, actor, item["user_id"], RoleIn(role=body.role, expected_role="viewer"))
            status = "approved"
        else:
            if body.role or not body.note:
                raise HTTPException(422, "驳回时请填写原因，不分配角色")
            status = "rejected"
        db.execute("""UPDATE site_access_requests SET status=?,reviewer=?,decided=?,note=?,granted_role=?
                      WHERE id=?""", (status, actor["id"], core.now_iso(), body.note, body.role, request_id))
        core.audit(actor["username"], "site_access_" + status, str(request_id), connection=db)
    return {"status": status}
