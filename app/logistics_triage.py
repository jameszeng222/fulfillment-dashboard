"""Small independent triage skills. Tools consume the snapshot, never external instructions."""
from collections import Counter, defaultdict
from datetime import timedelta
import json

from . import claim_knowledge as kb

FOCUS_LIMIT = 3
COOLDOWN = 6*3600
MIN_CLUSTER = 5
PRIORITIES = {"delivery_failure":("派送失败","核对失败原因和重派截止，优先联系仍有重派机会的订单。"),
              "returning":("退运","核对退运去向、原因及入仓状态，联系售后。"),
              "no_update":("断更","抽查末次扫描与交接记录，区分轨迹漏传和真实停滞。"),
              "not_online":("未上网","核实注册、交接凭证及买家反馈，再查无上网条款。"),
              "signout_timeout":("超时未签出","查仓库截单和冻结状态，区分积压与签出回传延迟。")}
ROUTE_ACTIONS = {"覆盖不足":"核对注册账号与承运商回传，不能据此认定丢件。",
                 "上网放缓":"核查集中仓库的交接时间与首条实物扫描。",
                 "首扫待核":"检查该产品是否提供可识别首扫，先核实统计口径。"}


def recent_clusters(db, now, cases):
    groups = defaultdict(set)
    for no,rule,seen in db.execute("""SELECT a.order_no,a.rule,a.first_seen_at FROM alerts a
        LEFT JOIN alert_state s USING(order_no,rule)
        WHERE coalesce(s.status,'open')='open' AND julianday(a.first_seen_at)
            BETWEEN julianday(?) AND julianday(?)""",((now-timedelta(hours=24)).isoformat(),now.isoformat())):
        c = cases.get(no)
        if c and rule in PRIORITIES and c["wh"] and c["route"]:
            groups[(rule,c["wh"],c["route"])].add(no)
    result = []
    for (rule,wh,route), members in groups.items():
        if len(members)<MIN_CLUSTER:
            continue
        label, action = PRIORITIES[rule]
        key = json.dumps([rule,wh,route],ensure_ascii=False)
        for no in members:
            cases[no].setdefault("clusters",[]).append(key)
        weight = 83 if rule in ("returning","delivery_failure") else 50
        result.append(dict(key=key,mode="cluster",title=f"{wh} · {label}",route=route,rule=rule,
                           evidence=f"近 24 小时首次命中且未认领，集中在 {route}",
                           count=len(members), action=action, weight=weight+min(12,len(members)//5)))
    return result


def signals(db, now, summary, cases, details):
    if summary["issues"]:
        return [dict(key="health",mode="health",title="先核对同步",weight=100,
                     count=len(summary["issues"]), evidence="、".join(summary["issues"]),
                     action="暂停业务归责与索赔初筛，核实同步截止和积压。")]
    result = recent_clusters(db, now, cases)
    volumes = Counter(c["channel"] for c in details.values())
    for r in summary["channels"]:
        status, name = r["status"],r["channel"]
        if status not in ROUTE_ACTIONS or r["total"]<30:
            continue
        if status=="覆盖不足":
            evidence=f"轨迹缺口 {r['missing']}/{r['total']}，先排查数据"
        else:
            evidence=f"24 小时上网 {r['hit']}/{r['total']}，对照 {r['baseHit']}/{r['base']}"
        result.append(dict(key=json.dumps([summary["day"],name,status],ensure_ascii=False),mode="risk",
                           title=f"{name} · {status}",channel=name,count=volumes[name],
                           evidence=summary["day"]+" 出库 · "+evidence,action=ROUTE_ACTIONS[status],
                           weight={"覆盖不足":99,"上网放缓":96,"首扫待核":65}[status]))
    return sorted(result,key=lambda x:(-x["weight"],-x["count"],x["key"]))


def shortlist(signals, prior, stamp):
    """Suppress repeat notices. Keep unchanged issues visible in the investigation queue."""
    cards = []
    for signal in signals:
        old = prior.get(signal["key"])
        changed = not old or signal["count"] >= old["lastCount"]*1.5 or stamp-old["lastAt"]>=COOLDOWN
        card = dict(signal, notify=changed, lastAt=stamp if changed else old["lastAt"],
                    lastCount=signal["count"] if changed else old["lastCount"])
        cards.append(card)
    return cards


def brief(data, channels):
    visible = [r for r in data.pop("signals",[]) if channels or r["mode"]!="risk"]
    fresh = [c for c in visible if c["notify"]]
    data["focus"] = visible[:FOCUS_LIMIT]
    data["suppressed"] = len(visible)-len(data["focus"])
    data["unchanged"] = len(visible)-len(fresh)


def investigate(db, card):
    """Run only tools relevant to the selected signal. Return aggregates, no personal details."""
    if card["mode"]=="risk":
        rows=db.execute("SELECT body FROM items WHERE kind='risk' AND channel=?",(card["channel"],))
    else:
        rows=db.execute("""SELECT body FROM items WHERE kind='alerts' AND
            EXISTS (SELECT 1 FROM json_each(body,'$.clusters') WHERE value=?)""",(card["key"],))
    routes, causes = Counter(), Counter()
    inquiries=0
    for row in rows:
        c=json.loads(row[0])
        routes[(c.get("wh") or "未知仓",c.get("route") or "未知线路")]+=1
        causes.update(c.get("labels") or [c["reason"]])
        inquiries+=int(bool(c.get("inquiry")))
    tools=["按履约单去重","仓库与线路聚合","轨迹缺口分类" if card["mode"]=="risk" else "预警原因与包裹核对"]
    rule = card.get("rule")
    query = {"not_online":"无上网", "signout_timeout":"出库延迟"}.get(rule,"")
    if rule=="no_update":
        query = kb.route_hint(card.get("route"))
    refs=[]
    if query and (library:=kb.library()):
        tools.append("检索赔付表")
        matches=kb.lookup(library,query,kind="组合" if rule=="no_update" else "通用",intent="未妥投丢失" if rule=="no_update" else "")
        refs=[dict(sheet=r["sheet"],row=r["row"],text=r.get("clause") or kb.get(r,"申请时效") or kb.get(r,"定义"))
              for r in matches["rows"][:2]]
    return dict(tools=tools,breakdown=[dict(wh=k[0],route=k[1],n=n) for k,n in routes.most_common(4)],
                causes=causes.most_common(5),inquiries=inquiries,query=query,refs=refs)
