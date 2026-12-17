import json
from unittest import TestCase

import pandas as pd

from app import core


class MissingTimes(TestCase):
    def test_missing_timestamps_are_json_null(self):
        row = {"签出时间": pd.NaT, "创建时间": pd.Timestamp("2026-12-14 22:18")}
        expected = {"签出时间": None, "创建时间": "2026-12-14T22:18:00"}
        self.assertEqual(core.clean(row), expected)
        self.assertEqual(json.loads(core.j(row)), expected)
