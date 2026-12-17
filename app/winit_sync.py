"""Pull WINIT's authorized read-only feeds into the fulfillment monitor."""
import argparse
import asyncio
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from getpass import getpass
from hashlib import md5, sha256
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from threading import Lock
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request

from . import core, winit
from .ops_gateway import bounded_read, opener
from .waybill import normalized


BEIJING = timezone(timedelta(hours=8))
PRODUCTION = "https://openapi.winit.com.cn/openapi/service"
SANDBOX = "https://sandboxopenapi.winit.com.cn/openapi/service"
LOG = logging.getLogger(__name__)
REQUEST_PACE = Lock()
NEXT_REQUEST = 0.0
HISTORY_BATCH_SIZE = 4
HISTORY_RETRY = timedelta(minutes=10)


def powershell(script, data=""):
    return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                          input=data.encode("utf-8"), capture_output=True, check=True, timeout=20,
                          creationflags=subprocess.CREATE_NO_WINDOW).stdout.decode("utf-8").strip()


def configure():
    if os.name != "nt":
        raise ValueError("请通过 WINIT_* 环境变量配置授权。")
    values = {key: (getpass if key in ("APP_KEY", "TOKEN", "CLIENT_SECRET") else input)(key + " ").strip()
              for key in winit.CONFIG_KEYS}
    if not all(values.values()):
        raise ValueError("所有授权字段均需填写。")
    values["SANDBOX"] = "true" if input("使用沙箱？[y/N] ").strip().lower() == "y" else "false"
    save_config(values)
    print("万邑通授权已保存在当前 Windows 用户的加密配置中。")


def save_config(values):
    path = winit.config_path()
    if path is None:
        raise ValueError("未找到当前 Windows 用户的数据目录。")
    sealed = powershell("""
        $ErrorActionPreference='Stop'
        [Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
        [void][Reflection.Assembly]::LoadWithPartialName('System.Security')
        $secret=[Text.Encoding]::Unicode.GetBytes([Console]::In.ReadToEnd())
        $sealed=[Security.Cryptography.ProtectedData]::Protect(
            $secret, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        [BitConverter]::ToString($sealed).Replace('-','')
    """, json.dumps(values, ensure_ascii=False))
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="ascii", dir=path.parent, delete=False) as temporary:
        temporary.write(sealed)
    try:
        os.replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def load_config():
    values = {key: core.setting(f"WINIT_{key}") for key in (*winit.CONFIG_KEYS, "SANDBOX")}
    path = winit.config_path()
    if not all(values[key] for key in winit.CONFIG_KEYS) and path and path.is_file() and os.name == "nt":
        values = load_protected_config(path)
    if not all(values.get(key) for key in winit.CONFIG_KEYS):
        raise ValueError("尚未配置万邑通查询授权和仓库编码。")
    warehouses = tuple(dict.fromkeys(re.split(r"[,，\s]+", values["WAREHOUSES"].upper().strip())))
    if any(not re.fullmatch(r"[A-Z0-9_-]{1,50}", item) for item in warehouses):
        raise ValueError("请填写万邑通实际仓库编码，多个仓库用逗号分隔。")
    return values, warehouses


def load_protected_config(path):
    return json.loads(powershell("""
        $ErrorActionPreference='Stop'
        [Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
        [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
        [void][Reflection.Assembly]::LoadWithPartialName('System.Security')
        $hex=[Console]::In.ReadToEnd().Trim()
        [byte[]]$sealed=for ($offset=0; $offset -lt $hex.Length; $offset+=2) {
            [Convert]::ToByte($hex.Substring($offset,2),16)
        }
        $secret=[Security.Cryptography.ProtectedData]::Unprotect(
            $sealed, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        [Text.Encoding]::Unicode.GetString($secret)
    """, path.read_text(encoding="ascii")))


class WinitClient:
    def __init__(self, config):
        self.config = config
        self.url = SANDBOX if config.get("SANDBOX", "").lower() == "true" else PRODUCTION

    def payload(self, action, data, timestamp):
        values = {"action": action, "app_key": self.config["APP_KEY"], "data": data,
                  "format": "json", "platform": self.config["PLATFORM"], "sign_method": "md5",
                  "timestamp": timestamp, "version": "1.0"}
        sorted_json = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        content = "".join(key + (sorted_json if key == "data" else values[key]) for key in sorted(values))
        def signature(secret):
            return md5((secret + content + secret).encode("utf-8")).hexdigest().upper()
        return {**values, "client_id": self.config["CLIENT_ID"], "language": "zh_CN",
                "sign": signature(self.config["TOKEN"]), "client_sign": signature(self.config["CLIENT_SECRET"])}

    def get(self, action, data):
        global NEXT_REQUEST
        for attempt in range(3):
            with REQUEST_PACE:
                sleep(max(0, NEXT_REQUEST - monotonic()))
                NEXT_REQUEST = monotonic() + 0.125
            timestamp = datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")
            body = json.dumps(self.payload(action, data, timestamp), ensure_ascii=False, sort_keys=True,
                              separators=(",", ":")).encode("utf-8")
            try:
                with opener.open(Request(self.url, data=body, headers={"Content-Type": "application/json; charset=utf-8"},
                                         method="POST"), timeout=45 if action == "queryOutboundOrderList" else 25) as response:
                    payload = json.loads(bounded_read(response, 12 * 1024 * 1024), parse_float=Decimal)
                if not isinstance(payload, dict) or str(payload.get("code")) != "0":
                    code = str(payload.get("code", "")) if isinstance(payload, dict) else ""
                    code = code if re.fullmatch(r"\d{1,20}", code) else "未知"
                    raise ValueError(f"{action} 返回错误码 {code}，请核对接口权限和配置。")
                result = payload.get("data")
                if "data" in payload and result in (None, ""):
                    return {"list": []}
                if not isinstance(result, dict):
                    raise ValueError(f"{action} 返回了无法识别的分页结果。")
                return result
            except HTTPError as error:
                status = error.code
                error.close()
                if status not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise ValueError(f"{action} 返回 HTTP {status}。") from None
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise ValueError(f"{action} 连接或响应超时。") from None
            sleep(2 ** attempt)

    def pages(self, action, parameters, style):
        size = {"fees": 200, "age": 500, "stock": 500, "outbounds": 50}[style]
        previous = total = None
        seen = 0
        for page in range(1, 5001):
            args = ({"pageParams": {"pageNo": page, "pageSize": size}} if style == "fees" else
                    {("pageNo" if style == "age" else "pageNum"): page, "pageSize": size})
            try:
                data = self.get(action, {**parameters, **args})
            except ValueError:
                LOG.warning("WINIT %s %s page %d failed", style, parameters.get("dateOrderedStartDate",
                            parameters.get("deducationTimeStart", "")), page)
                raise
            meta = data.get("pageParams") or data.get("page") or data
            page_total = integer(meta.get("totalCount", meta.get("TotalRows", meta.get("total"))))
            if page_total is not None:
                if style == "fees" and total is not None and page_total != total:
                    raise ValueError("万邑通费用总量发生变化，请重试")
                total = max(total or 0, page_total)
            rows = data.get("list")
            if rows is None and page_total == 0:
                rows = []
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError(f"{action} 缺少分页明细。")
            seen += len(rows)
            if style == "fees" and total is not None and seen > total:
                raise ValueError("万邑通费用返回超出总量")
            if core.managed_hub_site() and style != "fees":
                # Never continue a partial, unexpectedly large snapshot.
                remaining = getattr(self, "_hub_remaining", 50000)
                if max(len(rows), (total or 0) - seen + len(rows)) > remaining:
                    raise ValueError("万邑通本次增量超过限制，请核对同步范围。")
                self._hub_remaining = remaining - len(rows)
            if not rows:
                if total is not None and seen < total:
                    raise ValueError(f"{action} 的分页记录不完整。")
                return
            digest = sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False, default=str).encode()).digest()
            if digest == previous:
                raise ValueError(f"{action} 返回了重复页面。")
            previous = digest
            yield from rows
            limit = integer(meta.get("currentPageSize", meta.get("NumRows", meta.get("pageSize")))) or size
            if (total is not None and seen >= total) or (total is None and len(rows) < limit):
                return
        raise ValueError(f"{action} 超出分页上限，需缩小查询窗口。")


def text(row, key):
    value = row.get(key)
    return "" if value is None else str(value).strip()


def integer(value):
    return int(value) if value not in (None, "") else None


def amount(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("万邑通返回了无效金额。")
    return format(number, "f")


def day_range(today, count):
    return [today - timedelta(days=offset) for offset in reversed(range(count))]


def mark_success(db, dataset, day=None):
    db.execute("""INSERT INTO winit_sync_state(dataset,synced_at,error,snapshot_day) VALUES (?, ?, NULL, ?)
        ON CONFLICT(dataset) DO UPDATE SET synced_at=excluded.synced_at,error=NULL,
        snapshot_day=max(coalesce(winit_sync_state.snapshot_day,''),coalesce(excluded.snapshot_day,''))""",
               (dataset, core.now_iso(), str(day) if day else None))


def record_day(db, dataset, day, rows):
    db.execute("""INSERT INTO winit_sync_day VALUES (?, ?, ?, ?)
        ON CONFLICT(dataset,day) DO UPDATE SET rows=excluded.rows,attempted_at=excluded.attempted_at
        WHERE excluded.rows IS NOT NULL OR winit_sync_day.rows IS NULL""",
               (dataset, str(day), rows, core.now_iso()))


def fee_day(client, day, row_limit):
    # Private temporary database. Network I/O never holds a lock on ops.db.
    with closing(sqlite3.connect("")) as stage:
        stage.execute("CREATE TABLE removed(id TEXT PRIMARY KEY)")
        stage.execute("CREATE TABLE entries(id TEXT PRIMARY KEY,doc,pkg,tracking,code,name,amt,currency,stamp,adj)")
        seen = set()
        pages = client.pages("sms.incomeSettlement.pageChargeDetails",
                             {"deducationTimeStart": str(day), "deducationTimeEnd": str(day)}, "fees")
        for position, row in enumerate(pages, 1):
            if row_limit is not None and position > row_limit:
                raise ValueError("万邑通当日费用超过增量上限。")
            if text(row, "docType") != "1000810":
                continue
            key = text(row, "id")
            if not key:
                raise ValueError("万邑通费用明细缺少结算行 ID。")
            if key in seen:
                raise ValueError("重复的万邑通费用结算行")
            seen.add(key)
            if text(row, "isDelete") == "Y" or text(row, "isActive") == "N":
                stage.execute("INSERT INTO removed VALUES (?)", (key,))
                continue
            currency = text(row, "sourceCurrency").upper()
            if not currency:
                raise ValueError("万邑通费用明细缺少原币币种。")
            stage.execute("INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?)", (key, text(row, "businessDocumentNo").upper(), text(row, "packageNo").upper(),
                            normalized(row.get("trackingNo")), text(row, "chargeCode"), text(row, "chargeName"),
                            amount(row["sourceAmt"]), currency, text(row, "deducationTime") or text(row, "dateAcct"),
                            int(any(text(row, flag) == "Y" for flag in ("isAdjust", "isRebate", "isRecalculation")))))
        count = stage.execute("SELECT count(*) FROM entries").fetchone()[0]
        with core.ops() as db:
            db.execute("BEGIN IMMEDIATE")
            # Historical rows lack a reliable observation time. Never date them at replay time.
            db.executemany("""INSERT OR IGNORE INTO fee_first_seen
                SELECT 'winit',?1,unixepoch() WHERE NOT EXISTS (SELECT 1 FROM winit_fee WHERE id=?1)""",
                stage.execute("SELECT id FROM entries"))
            db.executemany("DELETE FROM winit_fee WHERE id=?", stage.execute("SELECT * FROM removed"))
            db.executemany("""INSERT INTO winit_fee VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                (outbound,package,tracking,charge,name,amount,currency,charged_at,adjustment)=
                (excluded.outbound,excluded.package,excluded.tracking,excluded.charge,excluded.name,
                 excluded.amount,excluded.currency,excluded.charged_at,excluded.adjustment)
                WHERE (outbound,package,tracking,charge,name,amount,currency,charged_at,adjustment) IS NOT
                (excluded.outbound,excluded.package,excluded.tracking,excluded.charge,excluded.name,
                 excluded.amount,excluded.currency,excluded.charged_at,excluded.adjustment)""",
                stage.execute("SELECT * FROM entries"))
            record_day(db, "fees", day, count)
            mark_success(db, "fees", day)
            if row_limit is not None:
                db.execute("DELETE FROM hub_fee_retry WHERE day=?", (str(day),))


def sync_fees(client, days, *, row_limit=None):
    if row_limit is None:
        for day in days:
            fee_day(client, day, None)
        return
    with core.ops() as db:
        db.execute("CREATE TABLE IF NOT EXISTS hub_fee_retry(day TEXT PRIMARY KEY,attempt INTEGER)")
        pending = [date.fromisoformat(r[0]) for r in db.execute(
            "SELECT day FROM hub_fee_retry ORDER BY attempt LIMIT 2")]
    failed = False
    for day in dict.fromkeys([*days, *pending]):
        try:
            fee_day(client, day, row_limit)
        except (ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error) as error:
            LOG.warning("WINIT fees %s retry (%s)", day, type(error).__name__)
            with core.ops() as db:
                db.execute("INSERT OR REPLACE INTO hub_fee_retry VALUES (?,unixepoch())", (str(day),))
            failed = True
    if failed:
        raise ValueError("部分万邑通账单日期待重试")


def save_outbounds(db, rows, *, incremental=False):
    changed = 0
    for row in rows:
        document = text(row, "documentNo").upper()
        if not document:
            raise ValueError("万邑通出库列表缺少出库单号。")
        packages = row.get("packageList") or []
        if not packages:
            packages = [{"packageNum": "", "trackingNos": [row.get("trackingNo")]}]
        # A partial page may temporarily omit tracking for a known package.
        # Never infer a link from a different package or an ambiguous history.
        previous = dict(db.execute("""SELECT package, min(tracking) FROM winit_package
            WHERE outbound=? AND package<>'' AND tracking<>'' GROUP BY package
            HAVING count(DISTINCT tracking)=1""", (document,)))
        current = {(r[0],r[1]) for r in db.execute(
            "SELECT package,tracking FROM winit_package WHERE outbound=?", (document,))}
        pairs = set()
        for package in packages:
            name = text(package, "packageNum").upper()
            numbers = package.get("trackingNos") or [row.get("trackingNo") if len(packages) == 1 else None]
            links = {normalized(number) for number in numbers} - {""}
            pairs.update((name, number) for number in links or {previous.get(name, "")})
        if incremental and current:
            # Only fill gaps here. The full feed owns corrections and package removals.
            missing = {name for name, number in current if not number} - {name for name, number in current if number}
            pairs = {(name, number) for name, number in pairs if number and name in missing}
            filled = {name for name, _ in pairs}
            pairs.update((name, number) for name, number in current if number or name not in filled)
        if current == pairs:
            continue
        db.execute("DELETE FROM winit_package WHERE outbound=?", (document,))
        db.executemany("INSERT INTO winit_package VALUES (?,?,?)",
                       [(document, name, number) for name, number in pairs])
        changed += 1
    return changed


def recent_outbounds():
    client, _ = configured_client()
    now = datetime.now(BEIJING).replace(tzinfo=None)
    return collect_recent(client, now)


def collect_recent(client, now):
    # WINIT accepts whole dates. Read newest pages first with overlap, never advance a full-day checkpoint.
    start = now - timedelta(hours=1)
    latest = {}
    for day in dict.fromkeys((now.date(), start.date())):
        feed = client.pages("queryOutboundOrderList", {
            "dateOrderedStartDate": str(day), "dateOrderedEndDate": str(day)}, "outbounds")
        for index, row in enumerate(feed, 1):
            document = text(row, "documentNo").upper()
            if not document:
                raise ValueError("万邑通出库列表缺少出库单号。")
            latest.setdefault(document, row)
            if index >= 600 or datetime.fromisoformat(text(row, "dateOrdered")) < start:
                break
    with core.ops() as db:
        db.execute("BEGIN IMMEDIATE")
        changed = save_outbounds(db, latest.values(), incremental=True)
        mark_success(db, "recent", now.date())
    return {"processed": changed}


def sync_outbounds(client, days):
    for day in days:
        if core.managed_hub_site():
            # A day is checkpointed in the same transaction as its package links.
            with core.ops() as db:
                if db.execute("""SELECT 1 FROM winit_sync_day WHERE dataset='outbounds'
                        AND day=? AND rows IS NOT NULL AND julianday(attempted_at)>julianday('now','-5 hours')""",
                        (str(day),)).fetchone():
                    continue
        rows = list(client.pages("queryOutboundOrderList",
                                 {"dateOrderedStartDate": str(day), "dateOrderedEndDate": str(day)}, "outbounds"))
        with core.ops() as db:
            db.execute("BEGIN IMMEDIATE")
            save_outbounds(db, rows)
            record_day(db, "outbounds", day, len(rows))
            mark_success(db, "outbounds", day)


def sync_stock(client, warehouses, day):
    entries = []
    for warehouse in warehouses:
        for row in client.pages("queryProductInventoryList4Page",
                                {"inventoryType": "Warehouse", "warehouseCode": warehouse}, "stock"):
            sku = text(row, "productCode")
            if not sku or text(row, "warehouseCode").upper() != warehouse:
                raise ValueError("万邑通库存明细的商品或仓库编码有误。")
            quantities = [integer(row.get(key)) for key in ("inStockQty", "qtyAvailable", "qtyWaitOut", "qtyFrozen", "qtyOrdered")]
            doi = text(row, "DOI")
            entries.append((str(day), warehouse, text(row, "warehouseName"), sku, text(row, "name"),
                            text(row, "specification"), text(row, "isReturnInventory"), *quantities,
                            float(doi) if re.fullmatch(r"\d+(?:\.\d+)?", doi) else None))
    with core.ops() as db:
        db.execute("DELETE FROM winit_stock WHERE day=?", (str(day),))
        db.executemany("INSERT INTO winit_stock VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", entries)
        mark_success(db, "stock", day)


def sync_age(client, warehouses, days):
    for day in days:
        entries = []
        for warehouse in warehouses:
            for row in client.pages("winit.ims.queryWarehouseReceiptDetails",
                                    {"warehouseCode": warehouse, "startTime": str(day), "endTime": str(day)}, "age"):
                age, units = integer(row["merchandiseAge"]), integer(row["totalQty"])
                sku = text(row, "merchandiseCode")
                charge_day = text(row, "chargeDate")[:10]
                adjustment = bool(row.get("recalcCompleteDate"))
                if (age is None or age < 0 or units is None or (units < 0 and not adjustment) or
                        text(row, "warehouseCode").upper() != warehouse or charge_day != str(day)):
                    raise ValueError("万邑通仓租明细缺少有效的库龄或仓库识别字段。")
                entries.append((str(day), warehouse, text(row, "warehouseName"), sku, text(row, "merchandiseName"),
                                text(row, "merchandiseBarcode"), text(row, "shelveDate"), age, units,
                                amount(row["totalPrice"]), text(row, "currency"), int(adjustment)))
        with core.ops() as db:
            db.execute("DELETE FROM winit_age WHERE day=?", (str(day),))
            db.executemany("INSERT INTO winit_age VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", entries)
            winit.refresh_age_daily(db, str(day))
            record_day(db, "age", day, len(entries))
            last_day = db.execute("SELECT max(day) FROM winit_age").fetchone()[0]
            db.execute("UPDATE winit_sync_state SET snapshot_day=? WHERE dataset='age'", (last_day,))
            mark_success(db, "age", last_day or day)


def refresh(dataset, count=None, *, fee_row_limit=None):
    lock_path = core.OPS_DB.with_name(f"winit-{dataset}-sync-lock.db")
    with closing(sqlite3.connect(lock_path, timeout=1)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            raise ValueError("另一个万邑通同步正在运行，请稍后重试。") from None
        refresh_locked(dataset, count, fee_row_limit=fee_row_limit)


def configured_client():
    config, warehouses = load_config()
    client = WinitClient(config)
    identity = sha256((client.url + "\0" + config["APP_KEY"]).encode()).hexdigest()
    with core.ops() as db:
        db.execute("INSERT OR IGNORE INTO winit_account VALUES (1, ?)", (identity,))
        if db.execute("SELECT identity FROM winit_account WHERE id=1").fetchone()[0] != identity:
            raise ValueError("已绑定另一个万邑通卖家账号，请先核对数据迁移。")
    return client, warehouses


def historical_fee_day(today):
    """Check one older day every two hours, prioritising gaps and older checks."""
    with core.ops() as db:
        db.execute("CREATE TABLE IF NOT EXISTS hub_fee_rotation(id INTEGER PRIMARY KEY,attempt INTEGER)")
        if db.execute("SELECT 1 FROM hub_fee_rotation WHERE attempt>unixepoch()-7200").fetchone():
            return []
        first = db.execute("SELECT substr(min(charged_at),1,10) FROM winit_fee WHERE charged_at<>''").fetchone()[0]
        if not first:
            return []
        row = db.execute("""
            WITH RECURSIVE days(d) AS (
                SELECT date(?) UNION ALL SELECT date(d,'+1 day') FROM days WHERE d<date(?,'-2 days')
            )
            SELECT d FROM days LEFT JOIN winit_sync_day s ON s.day=d AND s.dataset='fees'
            WHERE d<=date(?,'-2 days') AND (s.attempted_at IS NULL OR julianday(s.attempted_at)<julianday('now','-2 days'))
            ORDER BY s.rows IS NULL DESC, julianday(s.attempted_at), (s.rows>25000) DESC, d DESC LIMIT 1
        """, (first,str(today),str(today))).fetchone()
        db.execute("INSERT OR REPLACE INTO hub_fee_rotation VALUES(1,unixepoch())")
        return [date.fromisoformat(row[0])] if row else []


def refresh_locked(dataset, count, *, fee_row_limit=None):
    winit.init_store()
    try:
        client, warehouses = configured_client()
        with core.ops() as db:
            last = db.execute("SELECT snapshot_day FROM winit_sync_state WHERE dataset=?", (dataset,)).fetchone()
        today = datetime.now(BEIJING).date()
        if count is None and last and last[0] and dataset in ("fees", "outbounds"):
            overlap = 2 if dataset == "fees" else 7
            count = max(overlap, min(90, (today - date.fromisoformat(last[0])).days + overlap))
        if dataset == "fees":
            days = day_range(today, count or 2)
            if fee_row_limit is not None:
                days.extend(historical_fee_day(today))
            sync_fees(client, days, row_limit=fee_row_limit)
        elif dataset == "outbounds":
            sync_outbounds(client, day_range(today, count or 7))
        elif dataset == "stock":
            sync_stock(client, warehouses, today)
        else:
            sync_age(client, warehouses, day_range(today - timedelta(days=1), count or 3))
    except Exception:
        with core.ops() as db:
            db.execute("""INSERT INTO winit_sync_state(dataset,synced_at,error) VALUES (?, NULL, 'sync_failed')
                ON CONFLICT(dataset) DO UPDATE SET error=excluded.error""", (dataset,))
        raise


def record_periodic_start(dataset):
    with core.ops() as db:
        db.execute("""INSERT INTO winit_periodic_sync(dataset,started_at,status) VALUES (?, ?, 'running')
            ON CONFLICT(dataset) DO UPDATE SET started_at=excluded.started_at,next_at=NULL,status='running'""",
                   (dataset, core.now_iso()))


def record_periodic_finish(dataset, status, delay):
    next_at = (datetime.now().astimezone() + timedelta(seconds=delay)).isoformat(timespec="seconds")
    with core.ops() as db:
        db.execute("""UPDATE winit_periodic_sync SET status=?,next_at=?,
            succeeded_at=coalesce(?,succeeded_at) WHERE dataset=?""",
                   (status, next_at, core.now_iso() if status == "ok" else None, dataset))


async def sync_periodically(dataset, interval):
    while True:
        if not winit.configured():
            await asyncio.sleep(60)
            continue
        try:
            await asyncio.to_thread(record_periodic_start, dataset)
            await asyncio.to_thread(refresh, dataset)
        except Exception as error:
            LOG.warning("WINIT %s 同步失败 (%s)", dataset, type(error).__name__)
            delay, status = min(120, interval), "retrying"
        else:
            delay, status = interval, "ok"
        try:
            await asyncio.to_thread(record_periodic_finish, dataset, status, delay)
        except sqlite3.Error as error:
            LOG.warning("WINIT %s 同步状态写入失败 (%s)", dataset, type(error).__name__)
        await asyncio.sleep(delay)


HISTORY_DATASETS = ("fees", "outbounds", "age")


def queue_history(start, fees_start):
    today = datetime.now(BEIJING).date()
    # The recurring sync owns the current dates. Past charges and snapshots have fixed query windows.
    limits = {"fees": (fees_start, today - timedelta(days=2)),
              "outbounds": (start, today - timedelta(days=7)),
              "age": (start, today - timedelta(days=4))}
    winit.init_store()
    with core.ops() as db:
        db.executemany("""INSERT INTO winit_backfill_plan VALUES (?, ?, ?)
            ON CONFLICT(dataset) DO UPDATE SET start_day=min(start_day,excluded.start_day),
            end_day=max(end_day,excluded.end_day)""",
                       [(dataset, str(first), str(last)) for dataset, (first, last) in limits.items() if first <= last])


def history_progress():
    winit.init_store()
    with core.ops() as db:
        return winit.history_progress(db)


def pending_dates(dataset):
    retry_before = (datetime.now().astimezone() - HISTORY_RETRY).isoformat(timespec="seconds")
    with core.ops() as db:
        plan = db.execute("SELECT start_day,end_day FROM winit_backfill_plan WHERE dataset=?", (dataset,)).fetchone()
        if not plan:
            return []
        active = {row[0] for row in db.execute("""SELECT day FROM winit_sync_day
            WHERE dataset=? AND (rows IS NOT NULL OR attempted_at>?)""", (dataset, retry_before))}
    start, end = map(date.fromisoformat, plan)
    dates = day_range(end, (end - start).days + 1)
    return [day for day in reversed(dates) if str(day) not in active][:HISTORY_BATCH_SIZE]


def sync_history_day(dataset, client, warehouses, day):
    try:
        if dataset == "age":
            sync_age(client, warehouses, [day])
        else:
            {"fees": sync_fees, "outbounds": sync_outbounds}[dataset](client, [day])
    except Exception as error:
        LOG.warning("WINIT %s %s 回补失败 (%s)", dataset, day, type(error).__name__)
        with core.ops() as db:
            record_day(db, dataset, day, None)


async def backfill(dataset):
    while True:
        try:
            days = await asyncio.to_thread(pending_dates, dataset)
            if days and winit.configured():
                client, warehouses = await asyncio.to_thread(configured_client)
                await asyncio.gather(*(asyncio.to_thread(sync_history_day, dataset, client, warehouses, day)
                                       for day in days))
                continue
        except Exception as error:
            LOG.warning("WINIT %s 回补暂停 (%s)", dataset, type(error).__name__)
        await asyncio.sleep(60)


async def dispatch():
    await asyncio.gather(*(sync_periodically(dataset, interval) for dataset, interval in winit.SYNC_INTERVALS.items()),
                         *(backfill(dataset) for dataset in HISTORY_DATASETS))


def main():
    parser = argparse.ArgumentParser(description="配置和同步万邑通履约费用、库存及库龄")
    parser.add_argument("dataset", choices=("configure", "fees", "outbounds", "stock", "age", "backfill", "backfill-status"))
    parser.add_argument("--days", type=int, choices=range(1, 91), metavar="1..90")
    parser.add_argument("--from-date", type=date.fromisoformat)
    parser.add_argument("--fees-from", type=date.fromisoformat)
    args = parser.parse_args()
    try:
        if args.dataset == "configure":
            configure()
        elif args.dataset in ("backfill", "backfill-status"):
            if args.dataset == "backfill":
                if not args.from_date:
                    parser.error("backfill 需要 --from-date，格式 YYYY-MM-DD")
                queue_history(args.from_date, args.fees_from or args.from_date)
            print(json.dumps(history_progress(), ensure_ascii=False))
        else:
            refresh(args.dataset, args.days)
            print("万邑通数据同步完成。")
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    except (OSError, subprocess.SubprocessError):
        parser.exit(1, "无法读取或写入万邑通的本机配置。\n")
    except Exception as error:
        parser.exit(1, f"万邑通同步失败（{type(error).__name__}）。\n")


if __name__ == "__main__":
    main()
