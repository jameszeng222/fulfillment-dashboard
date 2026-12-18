"""Bounded logistics patrol. Reads only the site's current facts and alert mirror."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from contextlib import closing
import sqlite3

from .logistics_workflow import step
from app import alert_history, core, pages_api, waybill, logistics_triage

BJ = timezone(timedelta(hours=8))
MIN_SAMPLE, MIN_BASE, DROP = 30, 90, 10
CLAIM_RULES = {"transport_timeout", "no_update", "stagnation", "carrier_exception"}
PRIORITY = {"紧急": 0, "高": 1, "中": 2}
ADVICE = {
    "returning": "核对退运原因与退件去向，联系售后。",
    "delivery_failure": "核实派送失败原因、重派安排与自提期限。",
    "customs_hold": "核查清关材料及补件截止日。",
    "signout_timeout": "向仓库核对拣货、打包和交接状态。",
    "not_online": "核对仓库交接凭证与首扫回传。",
}


def local_time(epoch):
    return datetime.fromtimestamp(epoch, BJ).strftime("%Y-%m-%d %H:%M") if epoch else None


def health(db, now):
    jobs = {r["job"]: r for r in db.execute("SELECT * FROM hub_progress")}
    issues, clocks = [], {}
    for key, title, minutes in [
        ("wms_created", "WMS 创建", 30), ("wms_shipped", "WMS 签出", 30),
        ("wms_signed", "WMS 签收", 60), ("track17", "17TRACK", 30), ("alerts", "预警重算", 15),
    ]:
        job = jobs.get(key, {})
        stamp = job["success"] if job else None
        clocks[title] = local_time(stamp)
        if not stamp or now.timestamp()-stamp > 60*minutes or job["state"] in ("failed", "partial"):
            issues.append(title + "未更新或失败")
        elif key.startswith("wms_") and (job["cursor_ms"] or 0)/1000 < now.timestamp()-60*minutes:
            issues.append(title + "覆盖截止滞后")
        elif job["due"]:
            issues.append(f"{title}积压 {job['due']}")
    yesterday = now.date()-timedelta(days=1)
    dates = {str(yesterday-timedelta(days=i)) for i in range(4)}
    for r in db.execute("SELECT * FROM hub_creation_summary WHERE day BETWEEN ? AND ?", (min(dates), max(dates))):
        if (not r["failed"] and r["checked"] and r["upstream"] is not None and r["upstream"] == r["total"]
                and r["upstreamCanceled"] == r["canceled"]):
            dates.discard(r["day"])
    if dates:
        issues.append("创建量或取消量待对账 " + "、".join(sorted(dates)))
    return clocks, issues


def channels(con, today, issues):
    """Compare one mature ship day with the preceding two, using the page's 24h definition."""
    first, target, end = (today-timedelta(days=i) for i in (4, 2, 1))
    version = pages_api.transport_archive_version()
    if con.execute("SELECT archive_version FROM fct_analytics_info").fetchall() != [(version,)]:
        issues.append("上网快照版本变化，等待重算")
        return [], {}
    _, online = pages_api.analytics_snapshot.scan_source(con, version)
    cursor = con.execute(f"""
        SELECT coalesce(nullif(o.C端承运商,''),'未分类'),o.签出时间>=?,o.履约单号,
            o.仓库,o.当前渠道,t.覆盖,{pages_api.online_24h_fields(online)}
        FROM fct_analytics o LEFT JOIN fct_track_lookup t USING(履约单号)
        WHERE {pages_api.CHANNEL_COVERAGE} AND o.签出时间>=? AND o.签出时间<?
    """, [target, first, end])
    stats, detail = defaultdict(Counter), {}
    for channel, current, no, wh, route, coverage, due, hit in cursor.fetchall():
        if not due:
            continue
        s = stats[channel]
        missing = coverage != "tracked"
        if not current:
            s["base"] += 1
            s["baseHit"] += int(bool(hit))
            s["baseMissing"] += int(missing)
            continue
        s["total"] += 1
        s["hit"] += int(bool(hit))
        s["missing"] += int(missing)
        if missing or not hit:
            detail[no] = dict(no=no, wh=wh, route=route, channel=channel, gap=missing,
                              reason=pages_api.track_lookup.LABELS.get(coverage, "轨迹待核对")
                              if missing else "24 小时内无有效首扫")
    rows = []
    for name, s in stats.items():
        n, b = s["total"], s["base"]
        if not n:
            continue
        rate, base = 100*s["hit"]/n, 100*s["baseHit"]/b if b else None
        if s["missing"] and s["missing"]/n >= .1:
            status = "覆盖不足"
        elif issues or (b and s["baseMissing"]/b >= .1):
            status = "待核实"
        elif n < MIN_SAMPLE or b < MIN_BASE:
            status = "样本不足"
        elif not s["hit"] and not s["baseHit"]:
            status = "首扫待核"
        elif base-rate >= DROP:
            status = "上网放缓"
        else:
            status = "平稳"
        rows.append(dict(channel=name, total=n, hit=s["hit"], missing=s["missing"], base=b,
                         baseHit=s["baseHit"], baseMissing=s["baseMissing"], rate=round(rate, 1),
                         baseline=round(base, 1) if b else None, status=status))
    rank = ["覆盖不足", "上网放缓", "首扫待核", "待核实", "平稳", "样本不足"]
    return sorted(rows, key=lambda r: (rank.index(r["status"]), -r["total"], r["channel"])), detail


def pending(db):
    cases = {}
    sql = f"""SELECT order_no,rule,rule_cn,level,warehouse,current_channel,last_mile,
                     tracking_no,shipped_at,first_seen_at
              FROM ({alert_history.current_rows()}) WHERE state IN {alert_history.PENDING_STATES}
              ORDER BY CASE level WHEN '紧急' THEN 0 WHEN '高' THEN 1 ELSE 2 END,
                       is_main DESC, rule"""
    for no, rule, label, level, wh, route, channel, number, shipped, seen in db.execute(sql):
        if no not in cases:
            cases[no] = dict(no=no, wh=wh, route=route, channel=channel, level=level,
                             number=waybill.normalized(number), shipped=shipped, seen=seen,
                             rules=[], labels=[], advice=ADVICE.get(rule, "核查最新运输节点和承运商反馈。"))
        case = cases[no]
        case["rules"].append(rule)
        case["labels"].append(label)
        if case["number"] != waybill.normalized(number):
            case["number"] = ""
    return cases


def qualify(db, con, cases, now):
    """Only prepare inquiries for one-to-one links. No supplier writes or assumed eligibility."""
    candidates = {no for no,c in cases.items() if c["number"] and c["shipped"]
                  and CLAIM_RULES.intersection(c["rules"]) and not {"returning", "delivery_failure", "customs_hold"}.intersection(c["rules"])}
    numbers = {cases[no]["number"] for no in candidates}
    if not numbers:
        return
    packages = {}
    # Index lookups in small batches, never scan the entire fee ledger.
    keys = list(numbers)
    for start in range(0, len(keys), 400):
        part = keys[start:start+400]
        marks = ",".join("?" for _ in part)
        for number, outbound, package in db.execute(f"""
            SELECT tracking,min(outbound),min(package) FROM winit_package
            WHERE tracking IN ({marks}) GROUP BY tracking HAVING count(*)=1
        """, part):
            if outbound and package:
                packages[number] = (outbound, package)
    if not packages:
        return
    rows = con.execute("""
        WITH matched AS (
            SELECT 履约单号,单号归一,状态,已签收,签收时间,统计妥投北京时间,签出时间,
                   count(*) OVER (PARTITION BY 单号归一) AS uses
            FROM fct_analytics WHERE 单号归一 IN (SELECT unnest(?::VARCHAR[]))
        ) SELECT o.履约单号,o.单号归一,t.状态,t.最新事件时间,v.verified_at
          FROM matched o JOIN fct_track_lookup t USING(履约单号)
          JOIN trk_verification v ON v.number=o.单号归一 AND v.carrier=t.carrier
          CROSS JOIN (SELECT ?::TIMESTAMP AS asof_bj) clock
          WHERE v.outcome='verified' AND v.verified_at BETWEEN asof_bj-INTERVAL '24 hours' AND asof_bj
            AND o.签出时间 BETWEEN asof_bj-INTERVAL '30 days' AND asof_bj-INTERVAL '72 hours'
            AND t.最新事件时间 + INTERVAL '8 hours' BETWEEN o.签出时间 AND asof_bj-INTERVAL '72 hours'
            AND uses=1 AND o.状态 NOT IN ('已完成','已取消','仓库异常') AND o.已签收=0
            AND o.签收时间 IS NULL AND o.统计妥投北京时间 IS NULL AND o.签出时间 IS NOT NULL
            AND t.覆盖='tracked' AND t.状态 IN ('InTransit','Exception','Expired')
            AND t.最新事件时间 IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM hub_alert_queue q WHERE q.履约单号=o.履约单号)
    """, [list(packages), now.replace(tzinfo=None)]).fetchall()
    for no, number, stage, event, checked in rows:
        if no not in candidates or cases[no]["number"] != number:
            continue
        outbound, package = packages[number]
        if db.execute("SELECT count(*) FROM winit_package WHERE outbound=? AND package=?",
                      (outbound, package)).fetchone()[0] != 1:
            continue
        cases[no]["inquiry"] = dict(outbound=outbound, package=package, stage=stage,
                                    lastEvent=str(event + timedelta(hours=8))[:19],
                                    checked=str(checked)[:19] if checked else None)


def collect(db, con, now):
    trace = []
    clocks, issues = step(trace, health, lambda v: "、".join(v[1]) or "同步正常", db, now)
    cases = step(trace, pending, lambda v: f"{len(v)} 单在办", db)
    channels_report, details = step(trace, channels, lambda v: f"{len(v[0])} 个渠道，{len(v[1])} 单待核查"
                                    if v[0] else "无可比较样本或快照待重算", con, now.date(), issues)
    step(trace, qualify, lambda _: f"{sum('inquiry' in c for c in cases.values())} 单候选，未提交",
         db, con, cases, now, skip="数据待核对，暂停查件" if issues else None)
    summary = dict(trace=trace, asOf=local_time(now.timestamp()), clocks=clocks, issues=issues,
                   day=str(now.date()-timedelta(days=2)), start=str(now.date()-timedelta(days=4)),
                   end=str(now.date()-timedelta(days=3)), channels=channels_report,
                   total=len(cases), urgent=sum(c["level"]=="紧急" for c in cases.values()),
                   inquiries=sum("inquiry" in c for c in cases.values()),
                   reasons=dict(Counter(name for c in cases.values() for name in c["labels"]).most_common()))
    summary['signals'] = step(trace, logistics_triage.signals,
                              lambda v: "暂停业务归责，提示同步问题" if issues else f"{len(v)} 组风险",
                              db, now, summary, cases, details)
    return summary, cases, details


def scan():
    with closing(core.duck()) as con, closing(sqlite3.connect(
            core.OPS_DB.resolve().as_uri()+"?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        return collect(db, con, datetime.now(BJ))
