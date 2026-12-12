"""Administrator intake for an approved carrier import, kept outside the release tree."""
import asyncio
import hashlib
import os
from pathlib import Path
import tempfile

from fastapi import APIRouter, HTTPException, Request, Response

from . import carrier_history as history, core, ops_auth, permissions

router = APIRouter(prefix="/api/permissions/carrier-import")
upload_lock = asyncio.Lock()


def require_admin(request, *, mutation=False):
    if os.environ.get("OPS_SITE_ORIGIN", "").rstrip("/") != "https://biz.htwig.com:18700":
        raise HTTPException(404)
    with core.ops() as db:
        permissions.site_account(request, db, admin=True)
        if mutation:
            ops_auth.require_csrf(request, strict=True)


def status():
    folder = history.queue_directory()
    result = history.read_result(folder)
    if result.get("status") in ("sample_completed", "sample_failed") and result.get("sha256") == history.approved_sha():
        return result
    if (folder / "pending.zip").is_file():
        return {"status": "queued", "sha256": history.approved_sha()}
    return result or {"status": "empty"}


@router.get("")
def get_status(request: Request, response: Response):
    require_admin(request)
    response.headers["Cache-Control"] = "no-store"
    return status()


@router.post("", status_code=202)
async def upload(request: Request, response: Response):
    require_admin(request, mutation=True)
    response.headers["Cache-Control"] = "no-store"
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/zip":
        raise HTTPException(415, "请选择迁移 ZIP 包")
    size = request.headers.get("content-length")
    if size is not None and (not size.isascii() or not size.isdecimal() or len(size)>12 or int(size)>history.MAX_UPLOAD):
        raise HTTPException(413, "文件超过导入上限")
    if upload_lock.locked():
        raise HTTPException(409, "已有上传任务，请稍后查看状态")
    async with upload_lock:
        folder = history.queue_directory()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        expected = history.approved_sha()
        previous = status()
        if previous.get("status") in ("queued", "completed") and previous.get("sha256") == expected:
            return previous
        with tempfile.NamedTemporaryFile(dir=folder, prefix="upload-", delete=False) as f:
            temporary = Path(f.name)
        try:
            sha = hashlib.sha256()
            received = 0
            with temporary.open("wb") as out:
                async for block in request.stream():
                    received += len(block)
                    if received > history.MAX_UPLOAD:
                        raise HTTPException(413, "文件超过导入上限")
                    sha.update(block)
                    out.write(block)
                out.flush()
                os.fsync(out.fileno())
            if sha.hexdigest() != expected:
                raise HTTPException(422, "文件校验值与本站批准的批次不一致")
            require_admin(request, mutation=True)
            pending = folder / "pending.zip"
            if pending.exists():
                return status()
            # The single-worker launcher serializes uploads. Concurrent copies of the
            # same approved batch also have identical bytes; rename publishes all or none.
            temporary.replace(pending)
            return {"status": "queued", "sha256": expected}
        finally:
            temporary.unlink(missing_ok=True)
