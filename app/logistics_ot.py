"""Local OT follow-up only. No supplier writes or credentials."""
import json
from fastapi import HTTPException

from . import claim_knowledge as kb


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS ot_cases(
        id INTEGER PRIMARY KEY, no TEXT NOT NULL, outbound TEXT NOT NULL, package TEXT NOT NULL,
        tracking TEXT NOT NULL, route TEXT NOT NULL, state TEXT NOT NULL, actor TEXT NOT NULL,
        due INTEGER, updated INTEGER NOT NULL, rev INTEGER NOT NULL, finding TEXT NOT NULL,
        checked INTEGER NOT NULL, UNIQUE(no,outbound,package))""")
    db.execute("""CREATE TABLE IF NOT EXISTS ot_events(
        id INTEGER PRIMARY KEY, ticket INTEGER NOT NULL, at INTEGER NOT NULL,
        actor TEXT NOT NULL, state TEXT NOT NULL, note TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS ot_event_idx ON ot_events(ticket,id)")


def exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='ot_cases'").fetchone() is not None


def qualifies(c):
    return bool(c and c.get("inquiry") and "transport_timeout" in c["rules"])


def assess(c, ticket, issues):
    if issues:
        return "同步异常，暂停判断"
    if not c:
        return "已移出在办预警，需核实实际状态"
    if c["number"] != ticket["tracking"] or (c.get("route") or "") != ticket["route"]:
        return "运单或渠道变化，请核对原包裹"
    if not qualifies(c):
        return "当前不再满足 OT 初筛，核实最新轨迹"
    t = c["inquiry"]
    if (t["outbound"], t["package"]) != (ticket["outbound"],ticket["package"]):
        return "包裹映射变化，请核对原包裹"
    return "仍命中 OT 初筛"


def event(db, ticket, at, actor, state, note):
    db.execute("INSERT INTO ot_events(ticket,at,actor,state,note) VALUES(?,?,?,?,?)",
               (ticket,at,actor,state,note))


def follow_up(db, cases, issues, stamp):
    if not exists(db):
        return 0,0
    rows = db.execute("SELECT * FROM ot_cases WHERE state!='已结案'").fetchall()
    changed = 0
    for row in rows:
        finding = assess(cases.get(row["no"]),row,issues)
        due = row["due"] is not None and row["due"] <= stamp
        if finding != row["finding"] or due:
            note = ("复核到期。 " if due else "") + finding
            event(db,row["id"],stamp,"巡检","待复核",note)
            db.execute("""UPDATE ot_cases SET finding=?,checked=?,updated=?,state='待复核',
                          rev=rev+1,due=NULL WHERE id=?""",(finding,stamp,stamp,row["id"]))
            changed += 1
        else:
            db.execute("UPDATE ot_cases SET checked=? WHERE id=?",(stamp,row["id"]))
    return len(rows),changed


def create(db, no, actor, stamp, version):
    row = db.execute("SELECT body FROM items WHERE kind='alerts' AND no=?",(no,)).fetchone()
    c = json.loads(row[0]) if row else None
    if not qualifies(c):
        raise HTTPException(409,"当前履约单不符合超时未妥投初筛，请刷新巡检")
    t = c["inquiry"]
    ensure(db)
    args = (no,t["outbound"],t["package"])
    old = db.execute("SELECT id FROM ot_cases WHERE no=? AND outbound=? AND package=?",args).fetchone()
    if old:
        return {"id":old[0],"created":False}
    ticket = db.execute("""INSERT INTO ot_cases(no,outbound,package,tracking,route,state,actor,
        due,updated,rev,finding,checked) VALUES(?,?,?,?,?,'待复核',?,NULL,?,1,?,?)""",
        (*args,c["number"],c.get("route") or "",actor,stamp,"仍命中 OT 初筛",version)).lastrowid
    event(db,ticket,stamp,actor,"待复核",
          f"巡检 {version} · {'、'.join(c['labels'])} · 末次节点 {t['lastEvent']} · 轨迹核验 {t['checked']}。仅站内建案。")
    return {"id":ticket,"created":True}


def change(db, ticket, command, actor, stamp):
    row = db.execute("SELECT * FROM ot_cases WHERE id=?", (ticket,)).fetchone() if exists(db) else None
    if not row:
        raise HTTPException(404,"找不到案件")
    if row["rev"] != command.rev:
        raise HTTPException(409,"案件有更新，请重新打开核对")
    if (row["state"] == "已结案") != (command.action == "重开"):
        raise HTTPException(409,"当前状态不能执行此操作")
    note = command.note.strip()
    if len(note)<2:
        raise HTTPException(422,"请填写复核依据")
    due = stamp + command.hours*3600 if command.action=="观察" else None
    state = {"观察":"观察中","结案":"已结案","重开":"待复核","跟进":"待复核"}[command.action]
    db.execute("""UPDATE ot_cases SET state=?,actor=?,due=?,updated=?,rev=rev+1
                  WHERE id=?""",(state,actor,due,stamp,ticket))
    label = f"观察 {command.hours} 小时" if due else command.action
    event(db,ticket,stamp,actor,state,label+" · "+note)
    return {"id":ticket}


def pending_count(db):
    if not exists(db):
        return 0
    return db.execute("SELECT count(*) FROM ot_cases WHERE state='待复核'").fetchone()[0]


def listing(db, state, query, page):
    if not exists(db):
        return {"rows":[],"total":0,"pending":0}
    where = " WHERE state!='已结案'" if state=="在办" else " WHERE state=?"
    args = [] if state=="在办" else [state]
    if query:
        where += " AND (instr(upper(no),upper(?)) OR instr(upper(tracking),upper(?)) OR instr(upper(outbound),upper(?)))"
        args += [query]*3
    total = db.execute("SELECT count(*) FROM ot_cases"+where,args).fetchone()[0]
    rows = db.execute("SELECT * FROM ot_cases"+where+
        " ORDER BY state='待复核' DESC,updated DESC,id DESC LIMIT 20 OFFSET ?",[*args,(page-1)*20])
    return {"rows":[dict(r) for r in rows],"total":total,"pending":pending_count(db)}


def detail(db, ticket):
    row = db.execute("SELECT * FROM ot_cases WHERE id=?", (ticket,)).fetchone() if exists(db) else None
    if not row:
        raise HTTPException(404,"找不到案件")
    logs = db.execute("SELECT * FROM ot_events WHERE ticket=? ORDER BY id DESC LIMIT 50",(ticket,))
    hint = kb.route_hint(row["route"])
    refs = []
    if hint and (library := kb.library()):
        result = kb.lookup(library,hint,kind="组合",intent="未妥投丢失")
        refs = [dict(sheet=r["sheet"],row=r["row"],text=r.get("clause")) for r in result["rows"][:2]]
    return dict(row,events=[dict(e) for e in logs],hint=hint,refs=refs)
