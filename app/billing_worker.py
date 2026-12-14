"""Keep native billing extension failures outside the Cloudflare web process."""
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
import faulthandler
import logging
from multiprocessing import get_context, parent_process
import os
from threading import Lock, Thread


LOG = logging.getLogger("uvicorn.error")
_lock = Lock()
_pool = None
_enabled = False


class BillingWorkerUnavailable(RuntimeError):
    pass


def start():
    global _enabled
    with _lock:
        _enabled = True


def stop():
    global _enabled, _pool
    with _lock:
        _enabled = False
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


def _exit_with_parent(parent):
    # An orphan can retain the Windows log handle and block the next scheduled start.
    parent.join()
    os._exit(0)


def _enable_crash_trace():
    faulthandler.enable()
    parent = parent_process()
    if os.name == "nt" and parent is not None:
        Thread(target=_exit_with_parent, args=(parent,), daemon=True).start()


def run(operation, function, *args):
    global _pool
    with _lock:
        if _enabled and _pool is None:
            _pool = ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn"),
                                       initializer=_enable_crash_trace)
        pool = _pool
    if pool is None:
        return function(*args)
    try:
        return pool.submit(function, *args).result()
    except BrokenProcessPool:
        with _lock:
            replace = _pool is pool
            if replace:
                _pool = None
        if replace:
            pool.shutdown(wait=False, cancel_futures=True)
        LOG.error("账单子进程异常退出，费用任务类型 %s，下次查询自动重建子进程", operation)
        raise BillingWorkerUnavailable from None
