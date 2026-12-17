"""Synchronize YunExpress actual waybill deductions into the shared fulfillment ledger."""
import asyncio
from base64 import b64encode
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import hmac
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from time import monotonic, sleep, time, time_ns
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

from . import core
from .ops_gateway import bounded_read, opener
from .waybill import normalized
from .winit_sync import BEIJING, load_protected_config


SOURCE = "yunexpress"
BASE_URL = "https://openapi.yunexpress.cn"
FEE_PATH = "/v1/order/fee-details/get"
NOT_FOUND = "02082003"
BATCH_SIZE = 48
LOG = logging.getLogger(__name__)


def config_path():
    home = os.environ.get("LOCALAPPDATA")
    return Path(home) / "FulfillmentMonitorCloud" / "yunexpress.dpapi" if home else None


def load_config():
    config = {key: core.setting("YUNEXPRESS_" + name) for key, name in
              (("appId", "APP_ID"), ("appSecret", "APP_SECRET"), ("sourceKey", "SOURCE_KEY"))}
    if all(config.values()):
        return config
    path = config_path()
    return load_protected_config(path) if path and path.is_file() else None


class YunResponseError(Exception):
    def __init__(self, status, code=""):
        self.status = status
        self.code = str(code) if re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", str(code)) else ""
        super().__init__(status, self.code)


class Client:
    def __init__(self, config):
        self.config = config
        self.token = ""
        self.expires = 0.0
        self.next_request = 0.0

    def request(self, path, *, body=None, headers=None):
        # Sync one batch at a time, with a bounded request rate across waybills.
        sleep(max(0, self.next_request - monotonic()))
        self.next_request = monotonic() + 0.34
        request = Request(BASE_URL + path, data=body, headers={"Accept": "application/json", **(headers or {})})
        try:
            with opener.open(request, timeout=12) as response:
                data = json.loads(bounded_read(response, 1024 * 1024), parse_float=Decimal)
        except HTTPError as error:
            with error:
                try:
                    failure = json.loads(bounded_read(error, 64 * 1024))
                except (ValueError, OSError):
                    failure = {}
            code = failure.get("code") if isinstance(failure, dict) else ""
            raise YunResponseError(error.code, code) from None
        if not isinstance(data, dict):
            raise ValueError("云途返回的响应结构无效")
        return data

    def access_token(self):
        if self.token and monotonic() < self.expires:
            return self.token
        fields = {key: self.config[key] for key in ("appId", "appSecret", "sourceKey")}
        data = self.request("/openapi/oauth2/token", body=json.dumps({
            **fields, "grantType": "client_credentials"
        }).encode(), headers={"Content-Type": "application/json"})
        token = data.get("accessToken")
        if not isinstance(token, str) or not token:
            raise YunResponseError(401, data.get("code"))
        self.token = token
        self.expires = monotonic() + max(1, int(data.get("expiresIn") or 3600) - 60)
        return token

    def fees(self, tracking):
        path = FEE_PATH + "?" + urlencode({"waybill_number": tracking})
        for attempt in range(2):
            token = self.access_token()
            timestamp = str(time_ns() // 1_000_000)
            content = f"date={timestamp}&method=GET&uri={path}"
            digest = hmac.new(self.config["appSecret"].encode(), content.encode(), sha256).digest()
            try:
                data = self.request(path, headers={"date": timestamp, "sign": b64encode(digest).decode(),
                                                   "token": token, "Accept-Language": "zh-CN"})
                if data.get("success") is True:
                    return data.get("result")
                if str(data.get("code")) == NOT_FOUND:
                    return None
                raise YunResponseError(200, data.get("code"))
            except YunResponseError as error:
                if error.code == NOT_FOUND:
                    return None
                if attempt or error.status != 401:
                    raise
                self.token = ""


def money(value, currency):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("云途扣费金额无效") from None
    code = str(currency or "").strip().upper()
    if not amount.is_finite() or not re.fullmatch(r"[A-Z]{3}", code):
        raise ValueError("云途扣费金额或币种无效")
    return format(amount, "f"), "CNY" if code == "RMB" else code


def ledger_entries(tracking, result):
    if not isinstance(result, dict) or normalized(result.get("waybill_number")) != tracking:
        raise ValueError("云途扣费响应与查询运单不一致")
    transaction = str(result.get("transaction_type") or "")
    if transaction == "I":
        raise ValueError("云途充值记录无法归属履约运费")
    charged_at = datetime.fromisoformat(str(result.get("transaction_date") or "")).isoformat(sep=" ")
    details = result.get("fee_details") or []
    if not isinstance(details, list):
        raise ValueError("云途扣费明细无效")
    if not details:
        details = [{"fee_name": result.get("fee_name") or "运单扣费合计",
                    "amount": result.get("total_amount"), "currency": result.get("currency")}]
    entries = []
    for index, line in enumerate(details):
        name = str(line.get("fee_name") or "云途费用").strip()
        actual = line.get("deduction_amount")
        value, currency = money(actual, line.get("deduction_currency")) if actual is not None else money(
            line.get("amount"), line.get("currency"))
        charge = "last_mile" if name in ("最后一公里派送费", "尾程派送费") else SOURCE + ":" + name
        entries.append((SOURCE, f"{tracking}:{index}", "", tracking, "", tracking, charge, name,
                        value, currency, charged_at, int(transaction not in ("", "N") or Decimal(value) < 0)))
    return entries


def eligible_sql():
    return """regexp_full_match(单号归一,'YT[0-9]+') AND (
        lower(replace(trim(物流商),' ',''))='yunexpress' OR contains(coalesce(当前渠道,''),'云途')
        OR lower(replace(trim(C端承运商),' ',''))='yunexpress')"""


def due_waybills(now, limit, *, recent_days=None, historical=False):
    local = datetime.fromtimestamp(now, BEIJING).replace(tzinfo=None)
    boundary = datetime.now(BEIJING).date() - timedelta(days=recent_days or 30)
    shipped_filter = "" if recent_days is None else ("AND shipped < ?::DATE" if historical else "AND shipped >= ?::DATE")
    params = [] if recent_days is None else [boundary]
    with core.ops() as db:
        checks = db.execute("SELECT tracking,next_check,checked_at,status FROM yunexpress_fee_check").fetchall()
        billed = [r[0] for r in db.execute("SELECT DISTINCT tracking FROM fulfillment_fee_ledger WHERE source='yunexpress'")] if historical else []
    with closing(core.duck()) as db:
        facts = core.active_facts(core.order_facts(db))
        return db.execute(f"""WITH candidates AS (
            SELECT 单号归一 AS number, max(cast(签出时间 AS TIMESTAMP)) AS shipped
            FROM {facts} WHERE regexp_full_match(单号归一,'YT[0-9]+')
            GROUP BY 1 HAVING count(*)=1 AND shipped IS NOT NULL {shipped_filter}
                AND bool_or({eligible_sql()})),
            checks AS (SELECT unnest(?::VARCHAR[]) AS number,unnest(?::BIGINT[]) AS due,
                       unnest(?::BIGINT[]) AS checked,unnest(?::VARCHAR[]) AS state),
            billed AS (SELECT unnest(?::VARCHAR[]) AS paid),
            queue AS (SELECT *, (state='pending' AND shipped<=? AND shipped>?) AS urgent
                FROM candidates LEFT JOIN checks USING(number) LEFT JOIN billed ON number=paid)
            SELECT number,shipped FROM queue WHERE due IS NULL OR due<=? OR (urgent AND checked<=?)
            ORDER BY coalesce(urgent,false) DESC, paid IS NOT NULL AND due IS NULL, due IS NOT NULL, due, shipped DESC,number LIMIT ?""",
            [*params,*[[r[i] for r in checks] for i in range(4)],billed,local-timedelta(hours=24),
             local-timedelta(hours=48),now,now-7200,limit]).fetchall()


def pending_delay(age):
    if age < 86400:
        return min(21600, max(1, 86400-age))
    if age < 172800:
        return 7200
    return 21600 if age < 31*86400 else 7*86400


def save_check(tracking, shipped, rows, status):
    now = int(time())
    at = datetime.fromisoformat(str(shipped)).replace(tzinfo=BEIJING)
    age = now-int(at.timestamp())
    delay = {"paid": (86400 if age < 31*86400 else 30 * 86400),
             "pending": pending_delay(age), "invalid": 86400}[status]
    with core.ops() as db:
        if status == "paid":
            db.execute("""INSERT OR IGNORE INTO fee_first_seen SELECT 'yunexpress',?1,?2
                WHERE NOT EXISTS (SELECT 1 FROM fulfillment_fee_ledger
                                  WHERE source='yunexpress' AND tracking=?1)""", (tracking, now))
            db.execute("DELETE FROM fulfillment_fee_ledger WHERE source=? AND tracking=?", (SOURCE, tracking))
            db.executemany("""INSERT INTO fulfillment_fee_ledger
                (source,id,order_no,outbound,package,tracking,charge,name,amount,currency,charged_at,adjustment)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
        db.execute("""INSERT INTO yunexpress_fee_check(tracking,checked_at,next_check,status) VALUES (?,?,?,?)
            ON CONFLICT(tracking) DO UPDATE SET checked_at=excluded.checked_at,next_check=excluded.next_check,status=excluded.status""",
                   (tracking, now, now + delay, status))


def sync_batch(client, limit=BATCH_SIZE, *, recent_days=None, historical=False):
    lock_path = core.OPS_DB.with_name("yunexpress-fees-sync-lock.db")
    with closing(sqlite3.connect(lock_path, timeout=1)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            return 0
        batch = due_waybills(int(time()), limit, recent_days=recent_days, historical=historical)
        for tracking, shipped in batch:
            response = client.fees(tracking)
            if response is None:
                save_check(tracking, shipped, None, "pending")
                continue
            try:
                rows = ledger_entries(tracking, response)
            except (ValueError, AttributeError, TypeError):
                save_check(tracking, shipped, None, "invalid")
            else:
                save_check(tracking, shipped, rows, "paid")
        return len(batch)


async def dispatch():
    client = None
    while True:
        try:
            if not client:
                config = await asyncio.to_thread(load_config)
                client = Client(config) if config else None
            count = await asyncio.to_thread(sync_batch, client) if client else 0
        except YunResponseError as error:
            LOG.warning("云途费用同步暂停 (HTTP %s, code %s)", error.status, error.code)
            count = 0
        except Exception as error:
            LOG.warning("云途费用同步暂停 (%s)", type(error).__name__)
            count = 0
        await asyncio.sleep(2 if count else 180)
