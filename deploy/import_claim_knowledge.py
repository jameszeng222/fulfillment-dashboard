"""Compile the WINIT text tables offline. Keep the generated file outside Git."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import sys

from openpyxl import load_workbook


def compile_book(path):
    book = load_workbook(path, data_only=True, keep_links=False)
    updates, common, specific, grouped = book.worksheets
    if (common["A1"].value != "损失类型" or specific["B2"].value != "产品" or
            grouped["B3"].value != "产品" or "指定产品" not in specific.title or
            "组合产品" not in grouped.title):
        raise ValueError("Unrecognized WINIT layout")
    records = []
    def section(sheet, rows, kind, labels):
        anchors = {coord: sheet.cell(r.min_row, r.min_col)
                   for r in sheet.merged_cells.ranges for coord in r.cells}
        for n in rows:
            fields = {}
            for i,label in enumerate(labels,1):
                if not label:
                    continue
                c = anchors.get((n,i),sheet.cell(n,i))
                if c.value is None or not str(c.value).strip():
                    continue
                value = c.value.date().isoformat() if isinstance(c.value,datetime) else str(c.value).strip()
                fields[label] = [value,c.coordinate]
            if fields:
                records.append(dict(sheet=sheet.title,row=n,kind=kind,fields=fields))
    section(updates,range(4,updates.max_row+1),"更新",["","项目","地区","内容","生效时间"])
    section(common,range(2,34),"通用","损失 环节 场景 适用条件 定义 赔偿标准 申请时效 备注".split())
    section(common,range(35,common.max_row+1),"限制",["类别","内容"])
    tail = "地区 产品 赔偿标准 逆向 未妥投丢失 破损 妥投未收到 调查工作日 备注".split()
    section(specific,range(4,47),"指定",tail+["2021丢失索赔成功率","2021破损索赔成功率","2021妥投争议索赔成功率","格式","材料"])
    section(specific,[47,*range(50,specific.max_row+1)],"说明",["内容"])
    section(grouped,[1],"说明",["内容"])
    section(grouped,range(5,grouped.max_row+1),"组合",tail+["格式","材料"])
    if any(r["kind"] in ("组合","指定") and "产品" not in r["fields"] for r in records):
        raise ValueError("Product table changed")
    return dict(schema=1, source=path.name, sha256=sha256(path.read_bytes()).hexdigest(), records=records)


if __name__=="__main__":
    data = compile_book(Path(sys.argv[1]))
    with Path(sys.argv[2]).open("x",encoding="utf-8") as dest:
        json.dump(data,dest,ensure_ascii=False,separators=(",",":"))
    print(data["sha256"],len(data["records"]))
