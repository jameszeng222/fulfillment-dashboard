from io import BytesIO
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from app import exports


class HubExports(unittest.TestCase):
    def test_spreadsheet_keeps_identifiers_as_literal_text(self):
        data = exports.workbook(["运单号", "转单号", "邮编", "最新轨迹", "单量"],
                                [["'001234567890123456789", "'00002", "00501", "=1+2", 3]])
        cells = load_workbook(BytesIO(data)).active[2]
        self.assertEqual([c.value for c in cells], ["001234567890123456789", "00002", "00501", "=1+2", 3])
        self.assertTrue(all(c.data_type == "s" and c.number_format == "@" for c in cells[:4]))
        self.assertEqual(cells[-1].data_type, "n")

    @patch.object(exports, "record")
    def test_channel_exports_keep_day_mode_and_alert_counts(self, _record):
        days = tuple(range(1, 31))
        row = dict(channel="A", orders=10000, alertOrders=2000, alertRate=20,
                   avgDays=4, p90Days=5, workdayAvgDays=2, workdayP90Days=3,
                   deliveryCounts={str(d): d * 10 for d in days},
                   deliveryRates={str(d): d / 10 for d in days},
                   workdayDeliveryCounts={str(d): d * 200 + 1 for d in days},
                   workdayDeliveryRates={str(d): d * 2 for d in days})
        report = dict(dimension="lastmile", basis="created", rows=[row])
        rates = exports.channels_download({}, report, "workday", days, rates_only=True)
        sheet = load_workbook(BytesIO(rates.body)).active
        self.assertEqual(sheet.max_column, 64)
        self.assertEqual(sheet.freeze_panes, "E2")
        self.assertEqual(sheet["A2"].value, "创建到签收")
        self.assertEqual([c.value for c in sheet[2][4:]], [v for d in days for v in (d * 200 + 1, d * 2)])
        self.assertEqual([c.value for c in sheet[1][-2:]], ["30天内妥投单量", "30天内妥投率（%）"])
        natural = exports.channels_download({}, report, "calendar", days, rates_only=True)
        first = load_workbook(BytesIO(natural.body)).active[2]
        self.assertEqual([cell.value for cell in first[4:6]], [10, 0.1])
        comparison = exports.channels_download({}, report, "calendar", (1,))
        header, values = load_workbook(BytesIO(comparison.body)).active.values
        fields = dict(zip(header, values))
        self.assertEqual(fields["时效口径"], "创建到签收")
        self.assertEqual([fields["平均时效（天）"], fields["P90（天）"]], [4, 5])
        work = exports.channels_download({}, report, "workday", (1,))
        header, values = load_workbook(BytesIO(work.body)).active.values
        work_fields = dict(zip(header, values))
        self.assertEqual([work_fields["平均时效（天）"], work_fields["P90（天）"]], [2, 3])
        self.assertEqual(fields["轨迹异常率（%）"], 20)
        self.assertEqual(fields["曾预警单量"], 2000)
        self.assertEqual(fields["1天内妥投率（自然日，%，按总单量）"], 0.1)
