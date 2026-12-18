"""Fixed, read-only patrol plan. Keep execution evidence with the snapshot."""
from time import perf_counter

# Short operational descriptions live next to the functions invoked by the runner.
SKILLS = {
    "execute": ("自动值班", "站内报警、复查渠道监控、准备紧急 OT 核查材料"),
    "follow_up": ("OT 案件跟进", "核对在办案件的包裹、超时条件及观察期限"),
    "health": ("同步核对", "WMS、17TRACK、预警重算及近四日对账"),
    "pending": ("归并未结预警", "读取活动预警，按履约单去重"),
    "channels": ("渠道时效比较", "前天出库对比此前两日，核对覆盖与 24 小时首扫"),
    "qualify": ("万邑通查件初筛", "核对包裹映射、近期核验、末次节点与签收状态"),
    "signals": ("筛选风险", "优先检查同步问题，再按渠道和仓库线路归组"),
    "shortlist": ("重复提醒控制", "同组 6 小时内增长不足 50% 时标为持续观察"),
}


def step(trace, tool, describe, *args, skip=None):
    key = tool.__name__
    name, rule = SKILLS[key]
    start = perf_counter()
    result = None if skip else tool(*args)
    elapsed = round((perf_counter()-start)*1000, 1)
    trace.append(dict(skill=key, name=name, rule=rule, skipped=bool(skip),
                      ms=elapsed, result=skip or describe(result)))
    return result


def inquiry_plan(case):
    """Only for already qualified, fresh snapshot rows. Never supplies a send command."""
    t = case["inquiry"]
    timeout = "transport_timeout" in case["rules"]
    return dict(kind="OT" if timeout else None, steps=[
        ["轨迹核验", "已核对", f"{t['stage']} · 末次节点 {t['lastEvent']} · 核验 {t['checked']}"],
        ["包裹匹配", "已匹配", f"{t['outbound']} / {t['package']} · 运单 {case['number']}"],
        ["查件类型", "OT 待复核" if timeout else "暂缓",
         "命中运输超时，复核渠道承诺及最新签收状态。" if timeout else
         "没有命中运输超时。仅凭断更或异常不能推定超时未妥投。"],
        ["申请前核对", "待核实", "当前物流状态、供应商在办查件、单号归属及服务资格。"],
        ["万邑通查件", "未提交", "批量申请与事件订阅尚未接通。查件完成以后还需单独判断赔付条件。"],
    ])
