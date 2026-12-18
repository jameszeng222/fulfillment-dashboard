"""Text-only policy retrieval. A search hit is never a decision or tool instruction."""
from functools import lru_cache
from datetime import timedelta
import json
import re
import unicodedata

from . import core

REGIONS = {"美国":"US","德国":"DE","英国":"UK","澳大利亚":"AU","澳洲":"AU","加拿大":"CA","比利时":"BE"}
INTENTS = {"妥投未收到":("妥投未收到","妥投未收","妥投未得","签收未收到","显示签收","已签未收","虚假签收"),
           "破损":("破损","损坏","破包","损毁"),"未妥投丢失":("未妥投丢失","丢件","丢失","断更","停更","遗失","丢包")}
SCENES = {"无上网":("无上网","未上网","未揽收","没上网","没首扫","无首扫"),
          "缺件":("缺件","少件","少货"),"错发":("发错","错发","串货"),
          "漏发":("漏发","少发"),"出库延迟":("晚出库","出库延迟","超时未签出"),
          "贴标错误":("贴错标","贴标错误"),"免赔":("免责","免赔")}


@lru_cache(maxsize=2)
def read(path, revision):
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != 1:
        raise ValueError("Unsupported policy schema")
    return data


def library():
    path = core.OPS_DB.with_name("winit-claims.json")
    try:
        return read(path,path.stat().st_mtime_ns)
    except (OSError, ValueError):
        return None


def norm(text):
    text = unicodedata.normalize("NFKC",text).lower()
    return re.sub(r"[^a-z0-9一-龥]", "", text)


def get(row, name):
    return row["fields"].get(name, [""])[0]


def lookup(data, query="", region="", kind="", intent="", anchor=None):
    raw = unicodedata.normalize("NFKC",query).strip().upper()
    if not kind:
        kind = "组合" if "组合产品" in raw else "指定" if "指定产品" in raw else ""
    if not region:
        region = next((v for k,v in REGIONS.items() if k in raw), "")
        code = re.search(r"(?<![A-Z])(US|UK|DE|BE|CA|AU)(?![A-Z])",raw)
        if not region and code:
            region = code.group()
    chosen = intent or next((k for k,v in INTENTS.items() if any(x in raw for x in v)), "")
    scene = next((k for k,v in SCENES.items() if any(x in raw for x in v)), "")
    q = re.sub(r"(?<![A-Z])(US|UK|DE|BE|CA|AU)(?![A-Z])"," ",raw)
    for word in [*REGIONS,*(x for group in INTENTS.values() for x in group),
                 "索赔","赔付标准","理赔","赔付","怎么","能否","怎么办","多久","条件","材料","几天","可以","申请","的","吗"]:
        q = q.replace(word," ")
    q = re.sub(r"WF[-_ ]*GROUND","WINIT FULFILLMENT GROUND",q)
    q = re.sub(r"(?:WYT[-_ ]*)?WF[-_ ]*(?=\d日达|GROUND)"," ",q)
    q = re.sub(r"(?<=日达)[-_ ](?:ZONAL|WC2|TK).*","",q)
    q = re.sub(r"(?:组合产品|指定产品|渠道|万邑通|怎么赔|能赔|如何|标准|特批|例外|索赔)"," ",q)
    terms = [norm(t) for t in re.findall(r"[A-Z0-9]+日达|[A-Z0-9]+|[一-龥]+",q)]
    if scene and not any(re.search(r"[a-z]",t) for t in terms):
        terms = [scene]
    ranked = []
    for r in data["records"]:
        product = get(r,"产品")
        if kind and kind!=r["kind"] or region and get(r,"地区") not in ("",region,"ALL"):
            continue
        title = norm(product or " ".join(get(r,k) for k in ("类别","场景","环节","损失","适用条件")))
        body = norm(" ".join(v[0] for v in r["fields"].values()))
        if any(t not in body for t in terms):
            continue
        if chosen and not terms and not product and not kind and not any(t in body for t in INTENTS.get(chosen,(chosen,))):
            continue
        score = sum(10 if t in title else 1 for t in terms) + (3 if product else 0)
        if product and chosen:
            score += 2
        if product and terms and any(norm(p)=="".join(terms) for p in product.splitlines()):
            score += 40
        if scene and not product and scene in title:
            score += 35
        row = dict(r)
        if chosen and product:
            clause = get(r,chosen)
            row["clause"] = clause or "对应列为空，需核对原表"
            # Only plain A-scan day ranges. Never infer an A-scan from a warehouse or transit event.
            match = re.fullmatch(r"有A-?scan后(\d+)-(\d+)天内(?:可申请理赔|提交代客索赔申请)[。；]?",clause,re.I)
            if anchor and match:
                row["window"] = [str(anchor+timedelta(days=int(day))) for day in match.groups()]
        ranked.append((score,row))
    ranked.sort(key=lambda pair:-pair[0])
    return dict(source=data["source"], revision=data["sha256"][:10], count=len(data["records"]),
                region=region, intent=chosen, total=len(ranked), rows=[r for _,r in ranked],
                notes=[r for r in data["records"] if r["kind"]=="说明" and
                       ("组合产品" in r["sheet"] or r["row"] in (47,50,51,58,59,61))])


def route_hint(route):
    match = re.search(r"(?:WYT[-_ ]*)?(?:WF|Winit Fulfillment)[-_ ]*(2日达|3日达|5日达|7日达|Ground)",route or "",re.I)
    return match[1] if match else ""
