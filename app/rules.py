"""
规则中心：业务预警规则 + 渠道 SLA 的唯一来源。

页面（数据与规则）展示的文案、alerts.py 的判定口径、API 的筛选选项，
全部从这里取，避免"文档写一套、代码跑另一套"。
"""
from __future__ import annotations

import json

# ---------------------------------------------------------------- 预警规则

LEVEL_ORDER = {"紧急": 0, "高": 1, "中": 2}


def visible_alerts(carrier="carrier"):
    """All carriers participate in current alerts and history."""
    return "TRUE"


# 判定优先级（数字越小越优先，一单多命中时取最小者为主预警）
PRIORITY = {
    "signout_timeout": 1,
    "returning": 2,
    "carrier_exception": 3,
    "delivery_failure": 4,
    "customs_hold": 5,
    "no_update": 6,
    "stagnation": 7,
    "not_online": 8,
    "transport_timeout": 9,
}

RULES = [
    {
        "key": "signout_timeout",
        "name": "超时未签出",
        "category": "履约准备异常",
        "level": "高",
        "scope": "全部团队 · 待签出履约单",
        "trigger": "履约单创建后超过 24 小时仍未完成仓库签出",
        "basis": "ERP 创建时间 · 签出时间 · 出库单状态",
        "exclude": "已取消、人工冻结的履约单",
        "recovery": "ERP 回传签出时间后自动恢复",
        "enabled": True,
    },
    {
        "key": "not_online",
        "name": "物流未上网",
        "category": "未上网异常",
        "level": "高",
        "scope": "全部团队 · 全部渠道",
        "trigger": "已签出超过 2 个自然日，17TRACK 仍为「已收到信息」且没有有效揽收或运输扫描",
        "basis": "签出时间、17TRACK 电子预报状态及首条有效运输扫描",
        "exclude": "签出时间缺失、已妥投或已有有效运输扫描的履约单。查无此单和无查询结果归入轨迹覆盖。",
        "recovery": "出现 InTransit_PickedUp 等揽收轨迹后自动恢复",
        "enabled": True,
    },
    {
        "key": "transport_timeout",
        "name": "运输超时",
        "category": "运输异常",
        "level": "高",
        "scope": "全部团队 · 按渠道 × 国家 SLA",
        "trigger": "已签出未签收，且已过天数 > 该线路历史 P90 妥投天数 + 2 个工作日",
        "basis": "签出时间 · 仓库×物流商×目的国 历史已签收单的 P90 妥投天数",
        "exclude": "已签收；17TRACK 已显示 Delivered；取消单",
        "recovery": "签收或人工归档后退出待办",
        "enabled": True,
    },
    {
        "key": "no_update",
        "name": "物流断更",
        "category": "运输异常",
        "level": "高",
        "scope": "全部团队 · 运输中包裹",
        "trigger": "最后一条有效轨迹后超过 3 个工作日完全没有新轨迹",
        "basis": "17TRACK 最新事件时间 · 工作日历",
        "exclude": "派送失败、等待自提、同步失败、已签收",
        "recovery": "出现任一新的有效轨迹后自动恢复",
        "enabled": True,
    },
    {
        "key": "stagnation",
        "name": "物流停滞",
        "category": "运输异常",
        "level": "中",
        "scope": "全部团队 · 运输中包裹",
        "trigger": "期间仍有轨迹更新，但连续停留在同一节点超过 3 个工作日",
        "basis": "17TRACK 子状态 InTransit_Arrival · 停滞天数",
        "exclude": "海关节点（归入海关卡关）、同步失败",
        "recovery": "标准化地点或处理节点发生变化",
        "enabled": True,
    },
    {
        "key": "customs_hold",
        "name": "海关卡关",
        "category": "海关卡关",
        "level": "高",
        "scope": "跨境渠道",
        "trigger": "海关节点停留超过 3 个工作日，或 17TRACK 提示清关需补充资料",
        "basis": "17TRACK 子状态 ∈ {InTransit_CustomsProcessing, InTransit_CustomsRequiringInformation}",
        "exclude": "已放行、已离开海关节点",
        "recovery": "资料补充完成或清关放行",
        "enabled": True,
    },
    {
        "key": "delivery_failure",
        "name": "派送异常",
        "category": "派送异常",
        "level": "紧急",
        "scope": "全部末端派送渠道",
        "trigger": "派送失败、地址错误或不完整、等待自提，或收件人拒收",
        "basis": "17TRACK 派送状态、子状态，或最新轨迹描述中的地址异常",
        "exclude": "已签收，以及 PostNet 待自提且轨迹含 Shipment delivered to PostNet 的到站妥投单",
        "recovery": "重新派送、客户自提、签收或人工解决",
        "enabled": True,
    },
    {
        "key": "returning",
        "name": "包裹退运",
        "category": "包裹退运",
        "level": "紧急",
        "scope": "全部团队 · 全部渠道",
        "trigger": "17TRACK 识别包裹退运（退件中 / 已退回）",
        "basis": "17TRACK 子状态 ∈ {Exception_Returning, Exception_Returned}",
        "exclude": "无",
        "recovery": "退运完成或人工归档",
        "enabled": True,
    },
    {
        "key": "carrier_exception",
        "name": "其他异常",
        "category": "其他异常",
        "level": "紧急",
        "scope": "全部团队 · 全部渠道",
        "trigger": "17TRACK 异常无法归入运输、卡关、派送或退运等明确规则（丢件/破损/销毁/安全/取消）",
        "basis": "17TRACK 主状态 Exception 且子状态不在已明确分类内",
        "exclude": "延误、退运、拒收、派送失败、清关补资料",
        "recovery": "恢复运输、签收或人工确认关闭",
        "enabled": True,
    },
]

RULES_BY_KEY = {r["key"]: r for r in RULES}

# 明确不做（缺数据源），页面上也要写出来，避免被当成遗漏
NOT_IMPLEMENTED = [
    {"name": "履约单报错", "need": "ERP 建单/取号错误码"},
    {"name": "商品缺货", "need": "ERP 库存分配结果、缺货 SKU"},
    {"name": "拆单异常", "need": "ERP 订单分配物流渠道结果"},
]

# ---------------------------------------------------------------- 渠道 SLA

# 默认承诺时效（签出 → 签收，自然日）
DEFAULT_SLA_DAYS = 6
DEFAULT_TARGETS = {"d3": 40.0, "d5": 80.0, "d6": 90.0}

# 已知渠道的承诺时效（天）。未列出的走 DEFAULT_SLA_DAYS。
CHANNEL_SLA = {
    "WYT-USPS": 6,
    "Hete-Logistics": 6,
    "Yun Express": 8,
    "SF Express": 5,
    "DHL": 6,
    "UPS": 5,
    "YFH-Logistics": 6,
    "XS_Express": 10,
    "pep": 6,
    "postnet": 12,
    "BR-JZlogistic": 10,
    "Frodio-JYOFFline": 8,
}

# 各渠道的时效考核指标（达标率目标，百分比）
CHANNEL_TARGETS = {
    "WYT-USPS": {"d3": 45.0, "d5": 82.0, "d6": 92.0},
    "Hete-Logistics": {"d3": 40.0, "d5": 80.0, "d6": 90.0},
    "Yun Express": {"d3": 25.0, "d5": 60.0, "d6": 75.0},
    "SF Express": {"d3": 55.0, "d5": 88.0, "d6": 94.0},
    "DHL": {"d3": 40.0, "d5": 78.0, "d6": 88.0},
    "UPS": {"d3": 55.0, "d5": 90.0, "d6": 95.0},
    "postnet": {"d3": 10.0, "d5": 35.0, "d6": 55.0},
}

# 工作日判定（与 alerts.py 保持一致）
WORKDAY_RULE = "周一至周五计为工作日；法定节假日未剔除（如需精确请接入节假日日历）"


def _carrier_name(channel):
    return "postnet" if (channel or "").strip().casefold() in {"posnet", "postnet"} else channel


def sla_days(channel: str) -> int:
    return CHANNEL_SLA.get(_carrier_name(channel), DEFAULT_SLA_DAYS)


def targets(channel: str) -> dict:
    return CHANNEL_TARGETS.get(_carrier_name(channel), DEFAULT_TARGETS)


def public_rules():
    """给前端用的规则列表（按优先级排序）"""
    return sorted(RULES, key=lambda r: PRIORITY.get(r["key"], 99))


RULE_THRESHOLDS = {
    "signout_timeout": (1, "自然日", "自创建日起达到 {days} 个自然日仍未签出"),
    "not_online": (2, "自然日", "签出超过 {days} 个自然日，17TRACK 仍仅收到信息且没有有效运输扫描"),
    "transport_timeout": (2, "自然日", "已签出的包裹，从当前渠道 SLA 起点计时，超过承诺时效 + {days} 个自然日仍未签收"),
    "no_update": (3, "工作日", "运输中且最后有效轨迹距今超过 {days} 个工作日"),
    "stagnation": (3, "天", "到达目的地节点且记录的停滞时间超过 {days} 天"),
    "customs_hold": (3, "工作日", "清关中或要求补充资料，且轨迹距今超过 {days} 个工作日"),
}


def load_settings(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='fulfillment_settings'").fetchone():
        return {}, {}
    saved = {"rule": {}, "sla": {}}
    for kind, key, payload in db.execute("SELECT kind, name, payload FROM fulfillment_settings"):
        if kind in saved:
            saved[kind][key] = json.loads(payload)
    return saved["rule"], saved["sla"]


def save_setting(db, kind, key, value):
    db.execute("""CREATE TABLE IF NOT EXISTS fulfillment_settings (
        kind TEXT NOT NULL, name TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (kind, name)
    )""")
    db.execute("INSERT OR REPLACE INTO fulfillment_settings VALUES (?,?,?)",
               (kind, key, json.dumps(value, ensure_ascii=False)))


def effective_rules(overrides):
    result = []
    for source in public_rules():
        key = source["key"]
        config = overrides.get(key, {})
        rule = {**source, "enabled": config.get("enabled", source["enabled"]),
                "level": config.get("level", source["level"])}
        if key in RULE_THRESHOLDS:
            default, unit, trigger = RULE_THRESHOLDS[key]
            days = config.get("threshold", default)
            rule.update(threshold=days, thresholdUnit=unit, trigger=trigger.format(days=days))
        if key == "transport_timeout":
            rule.update(scope="履约单当前渠道", basis="当前渠道配置的 SLA 起点和承诺时效",
                        exclude="已签收、已取消、未签出、缺少配置口径所需的计时起点")
        result.append(rule)
    return result


def current_channel_slas(con, facts, overrides):
    result = {}
    for channel, carrier in con.execute(f"""
        SELECT 当前渠道, mode(物流商 ORDER BY 物流商)
        FROM {facts} o WHERE 当前渠道 IS NOT NULL GROUP BY 当前渠道
    """).fetchall():
        result[channel] = {"days": sla_days(carrier), "targets": dict(targets(carrier)),
                           "basis": "shipped", **overrides.get(channel, {})}
        if result[channel]["basis"] == "created":
            result[channel]["basis"] = "paid"
    return result


def sla_table(slas):
    if not slas:
        return "SELECT NULL::VARCHAR, NULL::INTEGER, NULL::VARCHAR WHERE FALSE", []
    return ("VALUES " + ",".join("(?,?,?)" for _ in slas),
            [value for channel, config in slas.items()
             for value in (channel, config["days"], config["basis"])])
