"""Build derived reports beside staged facts and publish them by exact source version."""
import asyncio
import gzip
from hashlib import sha256
import json
import logging
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from time import time

import duckdb

from . import core


LOG = logging.getLogger(__name__)
SKU = "sku.json.gz"
PRODUCT_LINE = "sku-lines.json.gz"
TRACK = "trajectory.parquet"


def directory():
    return core.DUCK_DB.resolve().parent / ".prepared-reports"


def _digest(value):
    return sha256(repr(value).encode()).hexdigest()[:32]


def rules_key(config, groups):
    return _digest((config.model_dump_json(), groups))


def path_for(snapshot, report, settings=""):
    report_version = 3 if report == SKU else 1
    version = _digest((report_version, snapshot, settings))
    return directory() / f"v1-{version}-{report}"


def current_rules():
    from . import channel_groups, trajectory_rules

    with core.ops() as db:
        return trajectory_rules.configuration(db), channel_groups.load(db)["groups"]


def _staged(stage, report):
    return directory() / f"stage-{stage.name}-{report}"


def _compressed_report(target, build, previous=None):

    if previous is not None and previous.is_file():
        try:
            shutil.copyfile(previous, target)
            return
        except FileNotFoundError:
            pass
    with gzip.open(target, "wt", encoding="utf-8", compresslevel=3) as output:
        json.dump(build(), output, ensure_ascii=False, separators=(",", ":"))


def _optional(report, destination, build):
    try:
        destination.unlink(missing_ok=True)
        build(destination)
        return True
    except Exception as error:
        LOG.warning("预计算 %s 更新失败 (%s)", report, type(error).__name__)
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def prepare(con, stage, previous, orders_changed, numbers):
    from . import product_lines, sku_analysis, trajectory_snapshot

    try:
        directory().mkdir(exist_ok=True)
    except OSError as error:
        LOG.warning("无法创建预计算目录 (%s)", type(error).__name__)
        return {}
    reports = {}
    if _optional(SKU, _staged(stage, SKU),
                 lambda target: _compressed_report(target, lambda: sku_analysis.calculate(con, 0),
                                                   None if orders_changed else path_for(previous, SKU))):
        reports[SKU] = ""
    line_version = product_lines.version()
    if _optional(PRODUCT_LINE, _staged(stage, PRODUCT_LINE), lambda target: _compressed_report(
            target, lambda: sku_analysis.calculate_lines(con, line_version),
            None if orders_changed else path_for(previous, PRODUCT_LINE, line_version))):
        reports[PRODUCT_LINE] = line_version
    try:
        config, groups = current_rules()
        settings = rules_key(config, groups)
    except Exception as error:
        LOG.warning("读取特殊轨迹规则失败 (%s)", type(error).__name__)
        return reports
    prior = path_for(previous, TRACK, settings)
    reuse = numbers is not None and prior.is_file()
    if _optional(TRACK, _staged(stage, TRACK), lambda target: trajectory_snapshot.build(
            con, config, groups, target, prior if reuse else None, numbers if reuse else None)):
        reports[TRACK] = settings
    return reports


def publish(stage, reports, staged_revision):
    try:
        revision = core.snapshot_key()
    except OSError:
        return
    if revision[1:] != staged_revision[1:]:
        return
    for report in (SKU, PRODUCT_LINE, TRACK):
        if report not in reports:
            continue
        try:
            _staged(stage, report).replace(path_for(revision, report, reports[report]))
        except OSError as error:
            LOG.warning("发布预计算 %s 失败 (%s)", report, type(error).__name__)


def _prune(keep):
    cache = directory()
    for report in (SKU, PRODUCT_LINE, TRACK):
        files = sorted(cache.glob(f"v1-*-{report}"), key=lambda path: path.stat().st_mtime_ns, reverse=True)
        for path in files[4:]:
            if path in keep:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    for path in cache.glob("stage-*"):
        try:
            if time() - path.stat().st_mtime > 3600:
                path.unlink(missing_ok=True)
        except OSError:
            pass


def refresh():
    """Fill missing reports for existing facts, rule edits, or interrupted builds."""
    from . import product_lines, sku_analysis, trajectory_snapshot

    line_version = product_lines.version()
    try:
        product_lines.load(line_version)
    except Exception as error:
        LOG.warning("预读品线对照表失败 (%s)", type(error).__name__)

    revision = core.snapshot_key()
    if revision[-1]:
        return
    config, groups = current_rules()
    settings = rules_key(config, groups)
    sku = path_for(revision, SKU)
    lines = path_for(revision, PRODUCT_LINE, line_version)
    track = path_for(revision, TRACK, settings)
    if sku.is_file() and lines.is_file() and track.is_file():
        _prune((sku, lines, track))
        return
    directory().mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="report-build-", dir=directory()) as workspace:
        facts = Path(workspace) / "facts.duckdb"
        shutil.copyfile(core.DUCK_DB, facts)
        if revision != core.snapshot_key():
            return
        with duckdb.connect(str(facts), read_only=True, config={"threads": 4}) as con:
            sku_ready = not sku.is_file() and _optional(SKU, facts.with_name(SKU), lambda target: _compressed_report(
                target, lambda: sku_analysis.calculate(con, 0)))
            lines_ready = not lines.is_file() and _optional(PRODUCT_LINE, facts.with_name(PRODUCT_LINE), lambda target: _compressed_report(
                target, lambda: sku_analysis.calculate_lines(con, line_version)))
            track_ready = not track.is_file() and _optional(
                TRACK, facts.with_name(TRACK), lambda target: trajectory_snapshot.build(con, config, groups, target))
        if revision != core.snapshot_key():
            return
        if sku_ready:
            facts.with_name(SKU).replace(sku)
            sku_analysis.report.cache_clear()
        if lines_ready and line_version == product_lines.version():
            facts.with_name(PRODUCT_LINE).replace(lines)
            sku_analysis.line_report.cache_clear()
        if track_ready and settings == rules_key(*current_rules()):
            facts.with_name(TRACK).replace(track)
    _prune((sku, lines, track))


async def maintain():
    await asyncio.sleep(8)
    while True:
        try:
            await asyncio.to_thread(refresh)
        except Exception as error:
            LOG.warning("后台报表预计算失败 (%s)", type(error).__name__)
        await asyncio.sleep(25)
