"""Bound the worker queue and age waiting jobs and database writers."""
from contextvars import ContextVar
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import count
from threading import Condition
from time import monotonic

LEVELS = {
    0: ("wms_created","wms_shipped","wms_review"),
    1: ("wms_signed","wms_completion","track17","alerts","wms_late","wms_integrity"),
    2: ("wms_cancel_times","winit_stock","winit_fees","winit_outbounds","winit_recent","yunexpress"),
    3: ("track17_history","yunexpress_history","winit_age"),
    4: ("daily_check","logistics_agent"),
}
LEVEL = {key: level for level, keys in LEVELS.items() for key in keys}
GROUPS = [
    ("track17","track17_history"), ("yunexpress","yunexpress_history"),
    ("winit_stock","winit_age","winit_fees","winit_recent"),
    tuple(k for k in LEVEL if k.startswith("wms_") and k != "wms_review"),
]
WORKERS = 5
_level = ContextVar("hub_job_priority", default=0)
_queue = Condition()
_waiters = {}
_ticket = count()
_busy = False


def night_check(now, success):
    local = datetime.fromtimestamp(now, timezone(timedelta(hours=8)))
    slot = local.replace(hour=2,minute=30,second=0,microsecond=0)
    if local < slot:
        return slot.timestamp()
    if local.hour < 5 and (success or 0) < slot.timestamp():
        return now
    return (slot + timedelta(days=1)).timestamp()


def ready(due, running, now):
    active = set(running)
    def rank(key):
        return (max(0, LEVEL.get(key, 2) - int((now-due[key])/180)), due[key], key)
    for key in sorted((k for k in due if k not in active and due[k]<=now), key=rank):
        if len(active) >= WORKERS:
            break
        if any(key in group and active.intersection(group) for group in GROUPS):
            continue
        # Leave one thread for new live work when all occupied slots are secondary.
        if len(active)==WORKERS-1 and not active.intersection(LEVELS[0]) and rank(key)[0]>0:
            continue
        active.add(key)
        yield key


def dispatch(key, action, *args):
    token = _level.set(LEVEL.get(key, 2))
    try:
        return action(*args)
    finally:
        _level.reset(token)


def writer_rank(entry, now):
    level, start, ticket = entry
    return max(0, level-int((now-start)/5)), ticket


@contextmanager
def write_turn():
    # Non-preemptive: finish an open transaction, then pick the next writer.
    # The SQLite process lock remains authoritative across processes.
    global _busy
    with _queue:
        ticket = next(_ticket)
        _waiters[ticket] = (_level.get(), monotonic(), ticket)
        try:
            while True:
                now = monotonic()
                if not _busy and min(_waiters,key=lambda k:writer_rank(_waiters[k],now)) == ticket:
                    _busy = True
                    break
                _queue.wait()
        finally:
            del _waiters[ticket]
    try:
        yield
    finally:
        with _queue:
            _busy = False
            _queue.notify_all()
