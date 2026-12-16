"""系统核心：配置、双库连接、会话与权限。"""
from __future__ import annotations

import json
import hashlib
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import duckdb
from fastapi import HTTPException, Request
from .ops_gateway import setting, site_origin

from .datapaths import ROOT, fact_database, operations_database

DUCK_DB = fact_database()
OPS_DB = operations_database()

SESSION_COOKIE = "fd_session"
DEFAULT_SESSION_SECONDS = 12 * 3600
HUB_SESSION_SECONDS = 30 * 86400
CLOUD_VIEWER_MARKER = "!cloud-viewer-invite"

OPERATIONS = frozenset({"edit", "archive", "export"})
BUSINESS_ADMIN = OPERATIONS | {"configure", "sync"}
ROLES = {
    "admin": {"label": "本站管理员", "capabilities": BUSINESS_ADMIN | {"manage_permissions"}},
    "logistics": {"label": "物流部", "capabilities": BUSINESS_ADMIN},
    "cs": {"label": "客服、运营", "capabilities": OPERATIONS},
    "viewer": {"label": "只读", "capabilities": frozenset()},
}


def can(user, capability):
    if capability == "export" and (user.get("preview") or user.get("openTest")):
        return False
    if capability in BUSINESS_ADMIN and "rights" in user.keys():
        return capability in user["rights"]
    return capability in ROLES.get(user["role"], {}).get("capabilities", ())


def role_details(role):
    return {"can_edit": can({"role": role}, "edit"),
            "role_label": ROLES.get(role, {}).get("label", role)}


# ---------------------------------------------------------------- 连接

def duck() -> duckdb.DuckDBPyConnection:
    """事实层只读连接。每次请求新建，用完即关（DuckDB 连接不是线程安全的）。"""
    settings = {"threads": min(8, os.cpu_count() or 4)}
    if managed_hub_site():
        settings.update(threads=2, memory_limit="512MB")
    for attempt in range(35):
        try:
            return duckdb.connect(str(DUCK_DB), read_only=True, config=settings)
        except (duckdb.IOException, duckdb.ConnectionException) as exc:
            if not managed_hub_site() or not any(k in str(exc).lower() for k in ("lock", "different configuration")):
                raise
            if attempt == 34:
                from .ops_gateway import GatewayError
                raise GatewayError("FACTS_BUSY", "履约库正在更新，请稍后重试。", 503) from None
            if attempt==4:
                # A reader has been waiting for ~750 ms. Let the independent
                # scheduler back off without writing to either business DB.
                try:
                    OPS_DB.with_name("hub-reader-wait").touch()
                except OSError:
                    pass
            time.sleep(min(.05 * 2**attempt, .5))


def snapshot_key(path=None):
    """Invalidate read caches when the updater publishes a different facts file."""
    filename = (path or DUCK_DB).resolve()
    info = filename.stat()
    try:
        wal = filename.with_name(filename.name + ".wal").stat()
        journal = (wal.st_size, wal.st_mtime_ns)
    except FileNotFoundError:
        journal = ()
    return filename, info.st_ino, info.st_size, info.st_mtime_ns, journal


def columns(con, table):
    return {row[0] for row in con.execute(
        """SELECT column_name FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = ?""", [table],
    ).fetchall()}


_LAST_MILE_3PE = ("3pe", "3pe express")
_LAST_MILE_3PE_LABEL = "3PE Express"


def last_mile_name(value):
    return _LAST_MILE_3PE_LABEL if value.strip().lower() in _LAST_MILE_3PE else value


def last_mile_sql(column):
    aliases = ", ".join(f"'{alias}'" for alias in _LAST_MILE_3PE)
    return f"CASE WHEN lower(trim({column})) IN ({aliases}) THEN '{_LAST_MILE_3PE_LABEL}' ELSE {column} END"


def order_facts(con):
    fields = columns(con, "fct_order")
    projection = f"f.* REPLACE ({last_mile_sql('f.C端承运商')} AS C端承运商)" if "C端承运商" in fields else "f.*"
    if "当前渠道" in fields:
        return f"(SELECT {projection} FROM fct_order f)"
    if "当前渠道" not in columns(con, "履约单明细"):
        return f"(SELECT {projection}, NULL::VARCHAR AS 当前渠道 FROM fct_order f)"
    return f"""(SELECT {projection}, c.当前渠道 FROM fct_order f LEFT JOIN (
        SELECT 履约单号, max(nullif(trim(当前渠道),'')) AS 当前渠道
        FROM 履约单明细 GROUP BY 履约单号
    ) c USING (履约单号))"""


def active_order(alias="o"):
    return f"{alias}.状态 IS DISTINCT FROM '已取消'"


def active_facts(facts="fct_order"):
    return f"(SELECT * FROM {facts} o WHERE {active_order()})"


def filter_values(value):
    if not value:
        return []
    if value.startswith("["):
        try:
            items = json.loads(value)
        except ValueError:
            items = None
        if isinstance(items, list) and all(isinstance(item, str) for item in items):
            return [item for item in items if item]
    return [item.strip() for item in value.split(",") if item.strip()]


def last_mile_filter_values(value):
    return list(dict.fromkeys(last_mile_name(item) for item in filter_values(value)))


@lru_cache(maxsize=1)
def _read_platform_names(path, modified_at):
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        return {str(row[0]).strip(): str(row[1]).strip()
                for row in book.active.iter_rows(min_row=2, max_col=2, values_only=True)
                if row[0] and row[1]}
    finally:
        book.close()


def platform_names():
    path = ROOT / "reference" / "平台对照表.xlsx"
    return _read_platform_names(path, path.stat().st_mtime_ns) if path.exists() else {}


@contextmanager
def ops():
    """操作层连接。WAL 模式，短事务。"""
    con = sqlite3.connect(OPS_DB, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ---------------------------------------------------------------- 会话

def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_sid() -> str:
    return secrets.token_urlsafe(32)


def managed_hub_site():
    return setting("FULFILLMENT_HUB_SITE").lower() == "true"


def session_seconds():
    hub = managed_hub_site()
    default = HUB_SESSION_SECONDS if hub else DEFAULT_SESSION_SECONDS
    maximum = HUB_SESSION_SECONDS if hub else 86400
    try:
        seconds = int(setting("SESSION_TTL_SEC") or default)
    except ValueError:
        return default
    return seconds if 60 <= seconds <= maximum else default


def secure_cookie(request):
    return bool(site_origin()) or request.url.scheme == "https"


def set_session_cookie(request, response, sid, max_age=None):
    response.set_cookie(SESSION_COOKIE, sid, httponly=True, secure=secure_cookie(request),
                        samesite="lax", max_age=max_age or session_seconds(), path="/")


def csrf_token(sid):
    return hashlib.sha256(("fd-csrf:" + sid).encode()).hexdigest()


def allowed_online_account(username):
    allowed = {name.strip() for name in setting("FULFILLMENT_ONLINE_USERS").split(",") if name.strip()}
    return not allowed or username in allowed


def allowed_session_account(user):
    if public_preview_enabled() and user["username"].startswith("cloud-viewer:"):
        return False
    return allowed_online_account(user["username"]) or (
        setting("FULFILLMENT_CLOUD_TICKETS").lower() == "true"
        and user["username"].startswith("cloud-viewer:")
        and user["role"] == "viewer"
        and user["password_hash"] == CLOUD_VIEWER_MARKER
    )


def create_session(username: str, ip: str = "", ua: str = "", max_age=None) -> tuple[str, str]:
    sid = new_sid()
    exp = (datetime.now(timezone.utc) + timedelta(seconds=max_age or session_seconds())).isoformat(timespec="seconds")
    with ops() as con:
        con.execute("INSERT INTO sessions (sid,username,created_at,expires_at,ip,ua) VALUES (?,?,?,?,?,?)",
                    (sid, username, now_iso(), exp, ip, (ua or "")[:200]))
        # 顺手清理过期会话
        con.execute("DELETE FROM sessions WHERE julianday(expires_at)<=julianday('now')")
    return sid, exp


def drop_session(sid: str):
    if not sid:
        return
    with ops() as con:
        con.execute("DELETE FROM sessions WHERE sid=?", (sid,))


def current_user(request: Request) -> dict | None:
    if open_test_enabled():
        return {"username": "open-test", "display_name": "开放测试",
                "role": "admin", "team": None, **role_details("admin"), "openTest": True}
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid:
        return None
    hub = managed_hub_site()
    # Only the legacy cloud-invite path needs the account marker.
    marker = "" if hub else ", u.password_hash"
    with ops() as con:
        row = con.execute(f"""
            SELECT s.username, s.expires_at, u.display_name, u.role, u.team, u.active{marker}
            FROM sessions s JOIN users u ON u.username = s.username
            WHERE s.sid = ?
        """, (sid,)).fetchone()
        if not row or not row["active"] or datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
            return None
        if hub:
            from .ops_auth import bound_to_hub
            if not allowed_online_account(row["username"]) or not bound_to_hub(con, row["username"]):
                return None
            from .permissions import policy
            rights, revision = policy(con, row["role"])
        elif not allowed_session_account(row):
            return None
    return {
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "role": row["role"],
        "team": row["team"],
        **role_details(row["role"]),
        **({"rights": rights, "accessRevision": f"{row['role']}:{revision}", "can_edit": "edit" in rights} if hub else {}),
    }


def open_test_enabled():
    return setting("FULFILLMENT_OPEN_TEST").lower() == "true"


def public_preview_enabled():
    return open_test_enabled() or setting("FULFILLMENT_PUBLIC_PREVIEW").lower() == "true"


def require_reader(request: Request) -> dict:
    user = current_user(request)
    if user:
        return {**user, "preview": False}
    if public_preview_enabled():
        return {"username": "preview", "display_name": "只读预览", "role": "viewer",
                "role_label": "访客", "can_edit": False, "team": None, "preview": True}
    raise HTTPException(status_code=401, detail="未登录或会话已过期")


def require_user(request: Request) -> dict:
    u = current_user(request)
    if not u:
        raise HTTPException(status_code=401, detail="未登录或会话已过期")
    return u


def require_capability(request: Request, capability: str) -> dict:
    user = require_user(request)
    if not can(user, capability):
        raise HTTPException(status_code=403, detail="当前角色没有操作权限")
    return user


def require_editor(request: Request) -> dict:
    return require_capability(request, "edit")


def audit(actor: str, action: str, target: str = "", detail=None, *, connection=None):
    sql = "INSERT INTO audit_log (ts,actor,action,target,detail) VALUES (?,?,?,?,?)"
    record = (now_iso(), actor, action, target,
              json.dumps(detail, ensure_ascii=False) if detail is not None else None)
    if connection is not None:
        connection.execute(sql, record)
        return
    with ops() as con:
        con.execute(sql, record)


# ---------------------------------------------------------------- 工具

def j(obj) -> str:
    """统一 JSON 输出：pandas/numpy 类型转原生。"""
    import math
    import numpy as np

    def conv(o):
        if isinstance(o, dict):
            return {k: conv(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [conv(v) for v in o]
        if isinstance(o, (np.integer,)):
            return int(o)
        if isinstance(o, (np.floating,)):
            f = float(o)
            return None if math.isnan(f) or math.isinf(f) else f
        if isinstance(o, float):
            return None if math.isnan(o) or math.isinf(o) else o
        if hasattr(o, "isoformat"):
            return o.isoformat()
        return o

    return json.dumps(conv(obj), ensure_ascii=False, default=str)

def clean(o):
    """把 pandas/numpy 的 NaN/NaT/np 类型转成 JSON 安全的值，供 FastAPI 直接返回。"""
    import math

    import numpy as np

    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    if isinstance(o, (np.floating, float)):
        f = float(o)
        return None if (math.isnan(f) or math.isinf(f)) else f
    if o is None:
        return None
    if hasattr(o, 'isoformat'):
        return o.isoformat()
    try:
        import pandas as pd
        if o is pd.NaT:
            return None
    except Exception:
        pass
    return o
