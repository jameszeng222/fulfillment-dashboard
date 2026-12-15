"""Hub access control and snapshot helpers for the bounded business modules."""
from contextlib import closing, contextmanager
import sqlite3

from fastapi import HTTPException

from . import core

ACCESS = {
    "complaints": {"admin", "logistics", "cs"},
    "inventory": {"admin", "logistics"},
    "fees": {"admin", "logistics"},
}
REQUIRED_TABLES = {
    "inventory": "winit_stock",
    "fees": "winit_fee",
}
# Complaints are checked separately because the table lives in ops.db too.
COMPLAINT_TABLE = "complaint_month"


def snapshot_path():
    """Bounded product-line snapshot written by deploy/build_hub_business.py."""
    return core.OPS_DB.with_name("hub-business.sqlite3")


@contextmanager
def snapshot():
    with closing(sqlite3.connect(snapshot_path().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        yield db


def eligible(user):
    return core.managed_hub_site() and not (user.get("preview") or user.get("openTest"))


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def permitted(user, key):
    return key in user["rights"] if "rights" in user else user["role"] in ACCESS[key]


def capabilities(user):
    if not eligible(user):
        return {}
    try:
        with core.ops() as db:
            tables = _tables(db)
    except Exception:
        return {}
    available = {
        "complaints": COMPLAINT_TABLE in tables,
        "inventory": REQUIRED_TABLES["inventory"] in tables,
        "fees": REQUIRED_TABLES["fees"] in tables,
    }
    return {key: permitted(user, key) and available[key] for key in ACCESS}


def require_role(request, key):
    user = core.require_user(request)
    if key not in ACCESS or user.get("preview") or user.get("openTest") or not permitted(user, key):
        raise HTTPException(403, "当前账号无此报表访问权限")
    return user


def mapping_version():
    if not core.managed_hub_site():
        return None
    p = snapshot_path()
    try:
        s = p.stat()
    except FileNotFoundError:
        return None
    return str(p), s.st_ino, s.st_size, s.st_mtime_ns
