# -*- coding: utf-8 -*-
"""模型消费倍率 / 峰谷价字段回归测试。"""
import datetime
import time
import unittest
from unittest import mock

import trae_catalog
import trae_proxy


def cst_ts(hour):
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime(2026, 12, 3, hour, tzinfo=tz).timestamp()


class ModelPricingTests(unittest.TestCase):
    def setUp(self):
        self.availability = mock.patch.object(
            trae_proxy, "model_availability", return_value=True)
        self.snapshot = mock.patch.object(
            trae_catalog, "load_snapshot", return_value={})
        self.availability.start()
        self.snapshot.start()

    def tearDown(self):
        self.snapshot.stop()
        self.availability.stop()

    def test_consumption_rate_becomes_price_factor(self):
        meta = {"display_name": "Seed-Code", "consumption_rate": 0.06,
                "enabled": True}
        item = trae_proxy.model_entry("Doubao-Seed-Code", meta, realm="cn")
        self.assertEqual(item["price_factor"], 0.06)
        self.assertEqual(item["consumption_rate"], 0.06)

    def test_cn_free_plan_locked_model_is_unavailable(self):
        meta = {"display_name": "GLM-5.4", "free_access": False,
                "enabled": True, "available": True}
        item = trae_proxy.model_entry("glm-5.4", meta, realm="cn")
        self.assertFalse(item["available"])
        self.assertTrue(item["upgrade_required"])
        self.assertEqual(item["access"], "upgrade_required")

    def test_activity_discount_exposes_original_rate(self):
        meta = {
            "display_name": "Seed-Code",
            "consumption_rate": 0.06,
            "features": {
                "consumption_rate": {"enable": True, "data": {"rate": 0.06}},
                "activity_discount": {
                    "enable": True,
                    "data": {"current": {
                        "discount_type": "subsidy",
                        "before_consumption_rate": 0.12,
                        "consumption_rate": 0.06,
                        "discount": 50,
                    }},
                },
            },
        }
        item = trae_proxy.model_entry("Doubao-Seed-Code", meta, realm="cn")
        self.assertEqual(item["price_factor"], 0.06)
        self.assertEqual(item["original_price_factor"], 0.12)
        self.assertEqual(item["activity_discount"]["type"], "subsidy")

    def test_off_peak_windows_and_active_state(self):
        meta = {
            "display_name": "DeepSeek-V4-Flash",
            "consumption_rate": 0.2,
            "features": {"activity_discount": {"data": {
                "current": {
                    "discount_type": "none",
                    "before_consumption_rate": 0.2,
                    "consumption_rate": 0.2,
                },
                "off_peak": {
                    "before_consumption_rate": 0.2,
                    "after_consumption_rate": 0.1,
                    "time_zone": "Asia/Shanghai",
                    "time_windows": [
                        {"weekdays": [1, 2, 3, 4, 5, 6, 7],
                         "start_minute": 0, "end_minute": 480},
                        {"weekdays": [1, 2, 3, 4, 5, 6, 7],
                         "start_minute": 1320, "end_minute": 1440},
                    ],
                },
            }}},
        }
        with mock.patch.object(trae_proxy.time, "time",
                               return_value=cst_ts(10)):
            daytime = trae_proxy.model_entry(
                "DeepSeek-V4-Flash", meta, realm="cn")
        with mock.patch.object(trae_proxy.time, "time",
                               return_value=cst_ts(23)):
            night = trae_proxy.model_entry(
                "DeepSeek-V4-Flash", meta, realm="cn")

        self.assertEqual(daytime["price_factor"], 0.2)
        self.assertEqual(daytime["price_factor_peak"], 0.2)
        self.assertEqual(daytime["price_factor_valley"], 0.1)
        self.assertEqual(len(daytime["off_peak"]["windows"]), 2)
        self.assertFalse(daytime["off_peak_active_now"])
        self.assertTrue(night["off_peak_active_now"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
