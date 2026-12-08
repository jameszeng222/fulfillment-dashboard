"""Import and report monthly logistics consultations from paired CSV exports."""

import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request, Response

from . import core


router = APIRouter(prefix="/api")
BEIJING = ZoneInfo("Asia/Shanghai")
SUMMARY_FIELDS = ("最终渠道", "年月", "发货单量", "咨询量", "负向反馈量")
TAG_FIELDS = ("最终渠道", "年月", "问题标签", "咨询量")
SCHEMA = """
CREATE TABLE IF NOT EXISTS complaint_month (
    month TEXT PRIMARY KEY, imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS complaint_channel (
    month TEXT NOT NULL, channel TEXT NOT NULL,
    shipped INTEGER, consultations INTEGER, negative INTEGER,
    PRIMARY KEY (month, channel)
);
CREATE TABLE IF NOT EXISTS complaint_tag (
    month TEXT NOT NULL, channel TEXT NOT NULL, tag TEXT NOT NULL, consultations INTEGER NOT NULL,
    PRIMARY KEY (month, channel, tag)
);
"""


def csv_rows(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        if not reader.fieldnames or not set(fields).issubset(reader.fieldnames):
            raise ValueError(f"{path.name} 缺少列：{'、'.join(fields)}")
        for row in reader:
            if not any(row.values()):
                continue
            if None in row or any(row[field] is None for field in fields):
                raise ValueError(f"{path.name} 第 {reader.line_num} 行列数不正确")
            yield tuple(row[field].strip() for field in fields)


def normalize_month(value):
    for pattern in ("%Y-%m", "%b %Y"):
        try:
            return datetime.strptime(value, pattern).strftime("%Y-%m")
        except ValueError:
            continue
    raise ValueError(f"无法识别月份：{value}")


def count(value):
    if value in ("", "-", "—"):
        return None
    digits = value.replace(",", "")
    if not digits.isascii() or not digits.isdecimal():
        raise ValueError(f"预期为非负整数，收到：{value}")
    return int(digits)


def read_exports(summary_file, tag_file):
    summary, tags = {}, {}
    reported = Counter()
    for channel, period, shipped, consultations, negative in csv_rows(summary_file, SUMMARY_FIELDS):
        key = (normalize_month(period), channel)
        values = tuple(map(count, (shipped, consultations, negative)))
        if key in summary:
            raise ValueError(f"渠道汇总存在重复记录：{key}")
        summary[key] = values
    if not summary:
        raise ValueError("渠道汇总表没有记录")
    for channel, period, label, consultations in csv_rows(tag_file, TAG_FIELDS):
        key = (normalize_month(period), channel)
        tag_key = (*key, label)
        amount = count(consultations)
        if not label or amount is None or key not in summary or tag_key in tags:
            raise ValueError(f"标签缺失、重复或无法关联渠道汇总：{key} {label}")
        tags[tag_key] = amount
        reported[key] += amount
    for key, (_, consultations, negative) in summary.items():
        if reported[key] != (consultations or 0) or (negative is not None and negative > (consultations or 0)):
            raise ValueError(f"渠道汇总与标签或负向反馈数量不一致：{key}")
    return summary, tags


def import_exports(db, summary, tags):
    months = sorted({month for month, _ in summary})
    imported_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    db.executescript(SCHEMA)
    db.execute("BEGIN IMMEDIATE")
    for table in ("complaint_channel", "complaint_tag"):
        db.executemany(f"DELETE FROM {table} WHERE month=?", ((month,) for month in months))
    db.executemany("INSERT INTO complaint_channel VALUES (?,?,?,?,?)",
                   ((*key, *values) for key, values in summary.items()))
    db.executemany("INSERT INTO complaint_tag VALUES (?,?,?,?)",
                   ((*key, amount) for key, amount in tags.items()))
    db.executemany("INSERT OR REPLACE INTO complaint_month VALUES (?,?)",
                   ((month, imported_at) for month in months))
    return months


def channel_name(channel):
    return "未标注渠道" if channel in ("", "-") else channel


def metrics(rows):
    result = {}
    for field in ("shipped", "consultations", "negative"):
        values = [row[field] for row in rows if row[field] is not None]
        result[field] = sum(values) if values else None
    for field in ("consultations", "negative"):
        matching = [row for row in rows if row[field] is not None and row["shipped"]]
        shipped = sum(row["shipped"] for row in matching)
        result[field + "Rate"] = round(100 * sum(row[field] for row in matching) / shipped, 4) if shipped else None
    return result


def group_metrics(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return [{"key": key, **metrics(items)} for key, items in sorted(groups.items())]


def previous_month(period):
    year, month = map(int, period.split("-"))
    return f"{year - 1:04d}-12" if month == 1 else f"{year:04d}-{month - 1:02d}"


def month_comparison(series):
    complete = [point for point in series if not point["partial"]]
    if len(complete) < 2:
        return None
    previous, current = complete[-2:]
    if previous_month(current["key"]) != previous["key"]:
        return None
    result = {"month": current["key"]}
    for field in ("consultationsRate", "negativeRate"):
        if current[field] is not None and previous[field] is not None:
            result[field] = round(current[field] - previous[field], 4)
    return result


def channel_negative_comparison(records, complete_months, months, channels):
    month = max((period for period in complete_months if not months or period in months), default=None)
    if not month:
        return {"month": None, "rows": []}
    previous = previous_month(month)
    previous_ready = previous in complete_months
    periods = {month, previous} if previous_ready else {month}
    grouped = defaultdict(list)
    for row in records:
        if row["month"] in periods and (not channels or row["channel"] in channels):
            grouped[row["channel"], row["month"]].append(row)
    comparisons = []
    for channel in sorted({channel for channel, _ in grouped}):
        rates = []
        for period in (previous, month):
            items = grouped[channel, period]
            measured = [row for row in items if row["negative"] is not None and row["shipped"]]
            available = metrics(measured or items)
            rates.append({"shipped": available["shipped"], "negative": available["negative"], "rate": available["negativeRate"]})
        before, after = rates
        change = None if before["rate"] is None or after["rate"] is None else round(after["rate"] - before["rate"], 4)
        comparisons.append({"channel": channel, "before": before, "after": after, "change": change})
    return {"month": month, "previousMonth": previous, "previousReady": previous_ready, "rows": comparisons}


def problem_analysis(rows, series, selected_tag):
    by_label = defaultdict(Counter)
    by_month = Counter()
    selected_channels = Counter()
    for row in rows:
        tag, channel, amount = row["tag"], row["channel"], row["consultations"]
        by_label[tag][channel] += amount
        if not selected_tag or selected_tag == tag:
            selected_channels[channel] += amount
            by_month[row["month"]] += amount
    tag_totals = {tag: counts.total() for tag, counts in by_label.items()}
    options = sorted(tag_totals, key=lambda item: (-tag_totals[item], item))
    total = sum(tag_totals.values())
    channels = sorted(selected_channels, key=lambda item: (-selected_channels[item], item))[:5]
    top = [{"label": tag, "consultations": tag_totals[tag]} for tag in options[:2]]
    results = []
    for tag in options:
        if selected_tag and tag != selected_tag:
            continue
        count = tag_totals[tag]
        values = [by_label[tag][channel] for channel in channels]
        results.append({"label": tag, "consultations": count, "share": round(100 * count / total, 2) if total else None,
                        "channels": values, "other": count - sum(values)})
    trend = [{"month": point["key"], "partial": point["partial"],
              "consultations": by_month[point["key"]] if point["consultations"] is not None else None}
             for point in series] if selected_tag and selected_tag in tag_totals else []
    return {"total": total, "options": options, "channels": channels, "top": top, "rows": results, "trend": trend}


def report(db, months=(), channels=(), selected_tag="", *, current_month=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='complaint_month' AND type='table'").fetchone():
        return {"status": "waiting"}
    published = db.execute("SELECT month, imported_at FROM complaint_month ORDER BY month").fetchall()
    if not published:
        return {"status": "waiting"}
    records = [{**row, "channel": channel_name(row["channel"])}
               for row in db.execute("""SELECT * FROM complaint_channel
                   WHERE shipped IS NOT NULL OR consultations IS NOT NULL OR negative IS NOT NULL""")]
    counts_by_month, counts_by_channel = Counter(), Counter()
    for row in records:
        counts_by_month[row["month"]] += row["consultations"] or 0
        counts_by_channel[row["channel"]] += row["consultations"] or 0
    selected = [row for row in records if (not months or row["month"] in months)
                and (not channels or row["channel"] in channels)]
    keys = {(row["month"], row["channel"]) for row in selected}
    tags = [{**row, "channel": channel_name(row["channel"])} for row in db.execute("SELECT * FROM complaint_tag")
            if (row["month"], channel_name(row["channel"])) in keys]
    current_month = current_month or datetime.now(BEIJING).strftime("%Y-%m")
    partial = {row["month"] for row in published if row["month"] >= min(
        current_month, datetime.fromisoformat(row["imported_at"]).astimezone(BEIJING).strftime("%Y-%m"))}
    complete_months = {row["month"] for row in published} - partial
    monthly = group_metrics(selected, "month")
    for point in monthly:
        point["partial"] = point["key"] in partial
    return {"status": "ready", "through": published[-1]["month"],
            "importedAt": max(row["imported_at"] for row in published),
            "months": [{"v": row["month"], "n": counts_by_month[row["month"]], "partial": row["month"] in partial}
                       for row in published],
            "channels": [{"v": name, "n": counts_by_channel[name]} for name in sorted(counts_by_channel)],
            "totalConsultations": counts_by_channel.total(),
            "summary": metrics(selected), "monthly": monthly, "comparison": month_comparison(monthly),
            "byChannel": group_metrics(selected, "channel"),
            "negativeComparison": channel_negative_comparison(records, complete_months, months, channels),
            "problems": problem_analysis(tags, monthly, selected_tag)}


@router.get("/complaints")
def complaint_report(request: Request, response: Response, month: str = Query("", max_length=1000),
                     channel: str = Query("", max_length=2000), tag: str = Query("", max_length=120)):
    if core.require_user(request).get("preview"):
        raise HTTPException(403, "物流客诉分析需要在线源站")
    response.headers["Cache-Control"] = "private, no-store"
    with core.ops() as db:
        db.execute("BEGIN")
        return report(db, set(core.filter_values(month)), set(core.filter_values(channel)), tag)


def main():
    parser = argparse.ArgumentParser(description="导入月度物流咨询汇总和问题标签 CSV")
    parser.add_argument("--summary", type=Path, required=True, help="渠道咨询汇总 CSV")
    parser.add_argument("--tags", type=Path, required=True, help="问题标签 CSV")
    args = parser.parse_args()
    try:
        summary, tags = read_exports(args.summary, args.tags)
    except (ValueError, OSError, csv.Error) as error:
        parser.error(str(error))
    with core.ops() as db:
        months = import_exports(db, summary, tags)
    print(f"已导入 {len(months)} 个月（{months[0]} 至 {months[-1]}），"
          f"{len(summary)} 行渠道汇总、{len(tags)} 行问题标签")


if __name__ == "__main__":
    main()
