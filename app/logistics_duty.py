"""Bounded site-side logistics tasks. Never issue supplier requests."""
import json
import re
from time import time
from . import claim_knowledge as kb, logistics_ot as ot, logistics_triage as triage
from .logistics_patrol import local_time

BOUND = 3


def ready(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='duty_news'").fetchone() is not None


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS duty_news(
        id INTEGER PRIMARY KEY, at INTEGER, audience TEXT, owner TEXT, title TEXT, note TEXT, tool TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS duty_seen(actor TEXT PRIMARY KEY, last INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS duty_watch(actor TEXT, channel TEXT, status TEXT,
        checked INTEGER, PRIMARY KEY(actor,channel))""")
    db.execute("""CREATE TABLE IF NOT EXISTS duty_drafts(no TEXT PRIMARY KEY, stamp INTEGER, body TEXT)""")


def emit(db, stamp, title, note, tool, channel=False, owner=""):
    db.execute("INSERT INTO duty_news(at,audience,owner,title,note,tool) VALUES(?,?,?,?,?,?)",
               (stamp,"channels" if channel else "track",owner,title,note,tool))


def watch_status(r):
    return r["status"] if r else "暂无成熟样本"


def prepare(case, library, cache):
    t = case["inquiry"]
    hint = kb.route_hint(case.get("route"))
    if hint and hint not in cache:
        matches = kb.lookup(library,hint,kind="组合",intent="未妥投丢失")["rows"] if library else []
        cache[hint] = [f"{r['sheet']} · 第 {r['row']} 行　{r.get('clause') or '需核实'}" for r in matches[:2]]
    refs = cache.get(hint,[])
    return dict(no=case["no"],hint=hint,refs=refs,text="\n".join([
        "万邑通查件与索赔核查草稿 · 未提交",
        f"履约单 {case['no']}　运单 {case['number']}",
        f"出库单 {t['outbound']}　包裹 {t['package']}",
        f"仓库 {case['wh']}　渠道 {case['route']}　签出 {case['shipped']}",
        f"命中 {'、'.join(case['labels'])}　末次节点 {t['lastEvent']}（北京）　{t['stage']}",
        f"轨迹核验 {t['checked']}。请核查最新实物扫描、延误原因及处理安排。",
        "条款线索（待核实产品和地区）",*(refs or ["没有确定匹配，请手动检索。"]),
        "待补核：在办查件与回复、A-scan 和期限、责任认定、货值及币种、证明材料和重复理赔记录。"
    ]))


def execute(db, summary, cases, stamp):
    first = not ready(db)
    ensure(db)
    db.execute("DELETE FROM duty_news WHERE at<?",(stamp-7*86400,))
    db.execute("DELETE FROM duty_drafts")
    now_issues = summary["issues"]
    pushed = 0
    for c in [c for c in summary["signals"] if first or c["notify"]][:BOUND]:
        unit = "项" if c["mode"]=="health" else "单"
        emit(db,stamp,c["title"]+" · "+str(c["count"])+unit,c["evidence"]+"。"+c["action"],"focus",c["mode"]=="risk")
        pushed+=1
    if ot.exists(db):
        changed=db.execute("SELECT count(*) FROM ot_cases WHERE state='待复核' AND updated=?",(stamp,)).fetchone()[0]
        if changed:
            emit(db,stamp,f"{changed} 个 OT 案件需要复核","观察到期或最新巡检判断发生变化。","ot")
    if now_issues:
        return pushed,0,0
    channels = {r["channel"]:r for r in summary["channels"]}
    watches = db.execute("SELECT * FROM duty_watch").fetchall()
    for w in watches:
        r = channels.get(w["channel"])
        state = watch_status(r)
        if state!=w["status"]:
            note=f"{w['status']} → {state}"
            if r:
                note+=f"。{summary['day']} 出库，24 小时上网 {r['hit']}/{r['total']}，覆盖缺口 {r['missing']} 单。"
            emit(db,stamp,w["channel"]+" 监控变化",note,"focus",True,w["actor"])
        db.execute("UPDATE duty_watch SET status=?,checked=? WHERE actor=? AND channel=?",
                   (state,stamp,w["actor"],w["channel"]))
    closed = set()
    if ot.exists(db):
        closed = {tuple(r) for r in db.execute("SELECT no,outbound,package FROM ot_cases WHERE state='已结案'")}
    eligible = [c for c in cases.values() if c["level"]=="紧急" and ot.qualifies(c)
                and (c["no"],c["inquiry"]["outbound"],c["inquiry"]["package"]) not in closed]
    cache,library={},kb.library()
    for c in sorted(eligible,key=lambda c:(c["inquiry"]["lastEvent"],c["no"]))[:BOUND]:
        draft = prepare(c,library,cache)
        db.execute("INSERT INTO duty_drafts VALUES(?,?,?)",(c["no"],stamp,json.dumps(draft,ensure_ascii=False)))
    return pushed,min(len(eligible),BOUND),len(watches)


def inbox(db,user,after=0):
    if not ready(db):
        return {"events":[],"unread":0,"last":0}
    name=user["username"]
    can="channels" in user["rights"]
    row=db.execute("SELECT last FROM duty_seen WHERE actor=?",(name,)).fetchone()
    seen=row[0] if row else 0
    rows=db.execute("""SELECT * FROM duty_news WHERE (audience='track' OR ?) AND (owner='' OR owner=?)
        AND at>=? ORDER BY id DESC LIMIT 30""",(can,name,int(time())-7*86400)).fetchall()
    return dict(events=[dict(id=r["id"],at=local_time(r["at"]),title=r["title"],note=r["note"],
                             tool=r["tool"],unread=r["id"]>seen) for r in rows if r["id"]>after],
                unread=sum(r["id"]>seen for r in rows),last=rows[0]["id"] if rows else 0)


def reply(text, tools, **extra):
    return dict(text=text,tools=tools,**extra)


def alerts_answer(data):
    rows=data["focus"]
    lines=[f"{data['asOf']}（北京）共 {data['total']:,} 单在办，{data['urgent']:,} 单含紧急预警。"]
    for i,c in enumerate(rows,1):
        unit="项" if c["mode"]=="health" else "单"
        lines.append(f"{i}. {c['title']} · {c['count']} {unit}。{c['action']}")
    if not rows:
        lines.append("目前没有达到集中提醒条件的风险。")
    return reply("\n".join(lines),["巡检快照","风险排序"],view="focus")


def watch(db, user, data, question):
    if "channels" not in user["rights"]:
        if any(w in question for w in ("监控","盯着","盯住","我的任务","渠道列表","哪些渠道")):
            return reply("当前账号没有渠道分析权限。",[])
        return None
    actor=user["username"]
    if question in ("我的任务","监控任务","我的监控","在盯什么","我在监控什么"):
        rows=db.execute("SELECT * FROM duty_watch WHERE actor=? ORDER BY channel",(actor,)).fetchall()
        lines=[f"{r['channel']} · {r['status']} · {local_time(r['checked'])}" for r in rows]
        return reply("\n".join(lines+["每轮巡检复查，状态变化时站内提醒。发送「取消监控 DHL」可停止。"]) if rows
                     else "尚未指定渠道。发送「监控 DHL」可持续跟进该渠道。",["个人监控任务"])
    match=re.fullmatch(r"(?:请|帮我|给我|请帮我)?(取消监控|停止监控|持续监控|监控|盯住|盯着|盯一下|开始监控)\s*(.{1,100})[。！!]?",question)
    if not match:
        return None
    name=match[2].rstrip("。！!").strip()
    if match[1] in ("取消监控","停止监控"):
        changed=db.execute("DELETE FROM duty_watch WHERE actor=? AND channel=? COLLATE NOCASE",(actor,name)).rowcount
        return reply(f"已停止你对 {name} 的监控。" if changed else "没有找到对应的监控任务。",["个人监控任务"])
    r=next((c for c in data["channels"] if c["channel"].lower()==name.lower()),None)
    if not r:
        return reply("没有精确匹配渠道，未创建任务。请发「监控 渠道名」，例如「监控 DHL」。",["渠道匹配"])
    if data["stale"] or data["issues"]:
        return reply("数据待核实，未创建任务。请重新巡检。",["数据状态"])
    db.execute("INSERT OR IGNORE INTO duty_watch VALUES(?,?,?,?)",(actor,r["channel"],r["status"],data["version"]))
    return reply(f"正在持续监控 {r['channel']}，当前为「{r['status']}」。每 30 分钟随巡检复查，状态变化时在站内提醒你。",
                 ["渠道核对","保存监控任务"],channel=r["channel"])

def answer(db, user, data, q, no, previous):
    q=q.strip()
    if not q:
        return reply("请输入问题或指令。",[])
    if previous and q in ("监控它","帮我监控它","持续监控它","盯住它","继续监控","停止监控","取消监控"):
        q=("取消监控 " if q in ("停止监控","取消监控") else "监控 ")+previous
    if ready(db):
        if result:=watch(db,user,data,q):
            return result
    if q in ("能做什么","你能做什么","帮助","怎么使用"):
        return reply("我可以查今日风险、分析具体渠道、按履约单号核对轨迹、持续监控渠道、准备索赔草稿。试试「调查 DHL」「监控 DHL」「我的任务」「取消监控 DHL」或「立即巡检」。供应商提交尚未接入。",[])
    if q in ("今天有什么异常","最新风险","今日简报","今日风险","今天有什么异常？","风险","异常","有什么风险"):
        return alerts_answer(data)
    pick=re.fullmatch(r"(?:调查|分析|查看|展开)(?:一下)?第?([一二三123])(?:条|项|个)?(?:风险)?",q)
    if pick:
        n="一二三123".index(pick[1])%3
        if n>=len(data["focus"]):
            return reply("当前巡检没有这一项。",["风险排序"])
        c=data["focus"][n]
        if c["mode"]=="health":
            return reply(c["evidence"]+"。"+c["action"],["同步核对"],view="trace")
        finding=triage.investigate(db,c)
        causes="、".join(f"{k} {v} 单" for k,v in finding["causes"])
        routes="、".join(f"{r['wh']} / {r['route']} {r['n']} 单" for r in finding["breakdown"])
        return reply("\n".join([c["title"],c["evidence"],routes,causes,c["action"]]),finding["tools"],
                     view="focus",channel=c.get("channel",""))
    if q in ("执行记录","巡检记录","我的案件","查件案件","特殊案例","赔付知识库"):
        view={"我的案件":"ot","查件案件":"ot","特殊案例":"special","赔付知识库":"knowledge"}.get(q,"trace")
        return reply(f"已找到{q}，可展开查看。",["站内记录"],view=view)
    unsafe = data["stale"] or data["issues"]
    if q in ("索赔草稿","准备索赔材料","准备索赔","自动索赔","哪些可以索赔","可以索赔吗","提交索赔") and not no:
        if unsafe or not ready(db):
            return reply("快照过期或数据未核实，暂停准备索赔材料。",["数据状态"])
        drafts=[json.loads(r[0]) for r in db.execute("SELECT body FROM duty_drafts WHERE stamp=? ORDER BY rowid",(data["version"],))]
        return reply(f"本轮 {data.get('otCount',0)} 单符合 OT 初筛。按末次节点从早到晚，为其中 {len(drafts)} 单紧急候选备好材料，最多 3 单。仍需核对资格与凭证。正式理赔接口未接入，没有提交。",
                     ["查询紧急 OT 草稿"],drafts=drafts,view="otList")
    if q in ("哪些需要查件","查件候选","OT 待核实","OT待核实"):
        return reply("数据待核实，暂停初筛。" if unsafe else
                     f"本轮有 {data['inquiries']} 单查件候选，其中 {data.get('otCount',0)} 单超时未妥投待核实。",
                     ["查件初筛"],view="otList")
    if q.startswith(("查条款","查赔付","检索条款")) or (not no and any(s in q for s in ("丢件","妥投未收到","免赔","赔付标准","赔偿标准","日达索赔"))):
        query=re.sub(r"^(查条款|查赔付|检索条款)","",q).strip()[:120]
        lib=kb.library()
        if not lib or not query:
            return reply("请打开赔付知识库核对具体产品。",["条款检索"],view="knowledge")
        matches=kb.lookup(lib,query)
        lines=[f"匹配 {matches['total']} 条，请核对地区与产品。"]
        for r in matches["rows"][:2]:
            clause=r.get("clause") or kb.get(r,"申请时效") or kb.get(r,"赔偿标准") or kb.get(r,"定义")
            lines.append(f"{r['sheet']} · 第 {r['row']} 行　{clause[:200]}")
        return reply("\n".join(lines),["WINIT 条款检索"],view="knowledge",query=query)
    # Resolve only exact order numbers. User text can never select an external write.
    token=re.search(r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{6,64}(?![A-Za-z0-9_-])",q)
    if token:
        no=token[0]
    if no and (token or any(w in q for w in ("这单","这票","该单","索赔","查件","跟进","最新轨迹","单号","到哪","签收","妥投","发货","什么时候"))):
        row=db.execute("SELECT body FROM items WHERE kind='alerts' AND no=?",(no,)).fetchone()
        if not row:
            return reply(f"{no} 不在本轮活动预警中。",["在办预警"],no=no,detail=True)
        c=json.loads(row[0])
        lines=[f"{no} · {c['wh']} / {c['route']}","、".join(c["labels"]),c["advice"]]
        extra=dict(no=no,detail=True)
        tools=["在办预警","包裹映射"]
        if c.get("inquiry") and not unsafe:
            t=c["inquiry"]
            lines.append(f"末次节点 {t['lastEvent']}（北京时间），轨迹核验 {t['checked']}。")
            if ot.qualifies(c):
                extra["canCreate"]=data["caseEdit"]
                lines.append("命中超时未妥投，可建立站内 OT 案件。")
            else:
                lines.append("不满足 OT 超时条件，暂缓建案。")
            if "索赔" in q or "材料" in q:
                extra["drafts"]=[prepare(c,kb.library(),{})]
                tools.append("整理核查材料")
        else:
            lines.append("当前没有可用查件草稿，需核实同步与包裹状态。")
        if "索赔" in q or "提交" in q:
            lines.append("没有向供应商提交。")
        return reply("\n".join(lines),tools,**extra)
    if re.search("索赔|赔偿申请|发起查件|提交查件",q):
        return reply("供应商写入接口尚未接入，没有提交。可发送「索赔草稿」查看自动整理的核查资料，或提供履约单号。",["检查接口状态"])
    channels=sorted(data["channels"],key=lambda r:-len(r["channel"]))
    channel=next((r for r in channels if re.search(r"(?<![a-z0-9])"+re.escape(r["channel"])+r"(?![a-z0-9])",q,re.I)),None)
    if not channel and previous and "渠道" not in q and any(w in q for w in ("它","刚才","原因","为什么","怎么办","具体","展开","哪","订单","继续调查")):
        channel=next((r for r in channels if r["channel"]==previous),None)
    if channel and "channels" in user["rights"]:
        r=channel
        name=r["channel"]
        lines=[f"{name} · {r['status']}。{data['day']} 出库 {r['total']} 单，24 小时内上网 {r['hit']} 单（{r['rate']}%），轨迹缺口 {r['missing']} 单。"]
        if r["base"] and r["status"] in ("上网放缓","平稳"):
            lines.append(f"对照期 {data['start']} 至 {data['end']} 为 {r['baseline']}%，变化 {r['rate']-r['baseline']:+.1f} 个百分点。")
        v=triage.investigate(db,dict(mode="risk",channel=name))
        if v["breakdown"]:
            lines.append("待核实分布　"+"、".join(f"{i['wh']} / {i['route']} {i['n']} 单" for i in v["breakdown"][:3]))
            lines.append("原因　"+"、".join(f"{k} {n} 单" for k,n in v["causes"][:3]))
        lines.append(triage.ROUTE_ACTIONS.get(r["status"],"数据不足时先核实覆盖与样本量。"))
        return reply("\n".join(lines),["渠道对照",*v["tools"]],channel=name,view="riskOrders")
    if any(w in q for w in ("今天","异常","风险","预警","紧急")) and not re.search("为什么|分析|建议|怎么|哪些渠道",q):
        return alerts_answer(data)
    if "哪些渠道" in q and channels and any(w in q for w in ("异常","风险","放缓")):
        risks=[r for r in channels if r["status"] in triage.ROUTE_ACTIONS]
        return reply("、".join(f"{r['channel']}（{r['status']}）" for r in risks) or "本轮没有达到条件的渠道。",["渠道对照"],view="focus")
    if "渠道" in q and channels and any(w in q for w in ("有哪些","哪些渠道","渠道列表")):
        return reply("、".join(f"{r['channel']}（{r['status']}）" for r in channels),["渠道对照"])
    return None
