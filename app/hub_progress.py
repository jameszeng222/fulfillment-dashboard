"""One checkpoint per fixed task. No payloads, order identifiers or upstream messages."""
from contextlib import contextmanager
from time import time

from . import core


@contextmanager
def store():
    with core.ops() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS hub_progress(
            job TEXT PRIMARY KEY, cursor_ms INTEGER, success INTEGER, attempted INTEGER,
            processed INTEGER, state TEXT, duration INTEGER, due INTEGER)""")
        yield db


def record(job, start, count, *, cursor=None, state="ok", due=None, span=None):
    now = int(time())
    with store() as db:
        db.execute("""INSERT INTO hub_progress VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(job) DO UPDATE SET
            cursor_ms=coalesce(excluded.cursor_ms,hub_progress.cursor_ms),
            success=coalesce(excluded.success,hub_progress.success),
            attempted=excluded.attempted,processed=excluded.processed,
            state=excluded.state,duration=excluded.duration,
            due=CASE WHEN excluded.state IN ('waiting','running','failed') THEN hub_progress.due
                     ELSE excluded.due END""",
            (job, cursor, now if state == "ok" else None, now, count, state, max(0,now-int(start)), due))


        if span and state == "ok":
            db.execute("""CREATE TABLE IF NOT EXISTS wms_speed(
                job TEXT PRIMARY KEY, span INTEGER, elapsed REAL, covered REAL, samples INTEGER)""")
            db.execute("""INSERT INTO wms_speed VALUES(?,?,?,?,1) ON CONFLICT(job) DO UPDATE SET
                span=excluded.span, elapsed=elapsed*0.75+excluded.elapsed,
                covered=covered*0.75+excluded.covered, samples=samples+1""",
                (job, span, max(.01, time()-start), span/1000))


def status():
    with store() as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM hub_progress ORDER BY job")]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='wms_speed'").fetchone():
            rates = {r["job"]: dict(r) for r in db.execute("SELECT * FROM wms_speed")}
            for row in rows:
                if row["job"] in rates:
                    row.update(rates[row["job"]])
        return rows
