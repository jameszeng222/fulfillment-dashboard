import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import duckdb

from app import api, core, wms_fulfillment as wms, wms_fulfillment_api as sync
from deploy.import_wms_fulfillment import item_rows, save_recipients


class CreationTest(unittest.TestCase):
    def test_creation_cursor_starts_today_then_resumes(self):
        now = 1800000000
        midnight = (now - (now + 8 * 3600) % 86400) * 1000
        with (patch.object(sync, "progress_for", return_value={}) as progress,
              patch.object(sync, "event_window", AsyncMock(return_value=[])) as fetch,
              patch.object(sync, "commit_window", return_value={"read": 0}),
              patch.object(sync.hub_progress, "record") as record):
            asyncio.run(sync.step("created", "test", now))
            start, end, lane = fetch.call_args.args
            self.assertEqual(lane, "created")
            self.assertLessEqual(start, midnight)
            self.assertLessEqual(end - start, 3600000)
            progress.return_value = {"cursor_ms": record.call_args.kwargs["cursor"]}
            asyncio.run(sync.step("created", "test", now))
            self.assertEqual(fetch.call_args.args[0], end - 120000)

    def test_name_only_replay_and_permissions(self):
        record = dict(performOrderNo="A", platCode="shop", warehouseCode="W", orderNo="B",
                      performOrderStateRemark="待分拣", createTime=1700000000000,
                      address={"firstName": "Sample", "lastName": "Test", "phone": "private"},
                      performDetails=[{"skuCode": "SKU", "amount": 1}])
        row = wms.project(wms.project(record))
        self.assertEqual(row["consigneeName"], "Sample Test")
        self.assertNotIn("private", str(row))
        self.assertEqual(item_rows([row])[0][0][14:17], (None, None, None))
        values = ["A", "shop", "W", wms.local_time(record["createTime"]), "B"]
        detail = dict(zip(["履约单号", "平台", "仓库", "创建时间", "订单号"], values))
        reader = dict(rights=["track"])
        with duckdb.connect() as db, patch.object(core, "managed_hub_site", return_value=True):
            db.execute("""CREATE TABLE fct_order AS SELECT ? AS 履约单号, ? AS 平台, ? AS 仓库,
                        ? AS 创建时间, ? AS 订单号, '待分拣' AS 状态""", values)
            self.assertIsNone(api.local_recipient(db, detail, reader))
            self.assertEqual(save_recipients(db, [row]), 1)
            self.assertEqual(save_recipients(db, [row]), 0)
            changed = dict(row, consigneeName="S*** T***")
            self.assertEqual(save_recipients(db, [changed], fill_only=True), 0)
            self.assertEqual(save_recipients(db, [changed]), 1)
            self.assertEqual(save_recipients(db, [dict(row, consigneeName=None)]), 0)
            self.assertEqual(save_recipients(db, [dict(row, orderNo="C")]), 0)
            self.assertEqual(api.local_recipient(db, detail, reader), "S*** T***")
            self.assertIsNone(api.local_recipient(db, dict(detail, 仓库="X"), reader))
            for limited in ({}, dict(reader, preview=True), dict(reader, openTest=True)):
                self.assertIsNone(api.local_recipient(db, detail, limited))
