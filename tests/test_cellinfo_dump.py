"""辅助 APK（getAllCellInfo）JSON 解析 + 与 registry 合并的覆盖逻辑测试。"""

from __future__ import annotations

import json
import unittest
from datetime import datetime

from collector.merge import SampleMetrics, _apply_cell_dump, extract_metrics
from collector.parsers.cellinfo_json import parse_cell_dump
from collector.parsers.registry import parse_registry
from tests.collector_fixtures import load_fixture

CAPTURED = datetime(2026, 12, 7, 12, 0, 0)


def load_dump_payload() -> dict:
    return json.loads(load_fixture("cellinfo_dump.json"))


def make_metrics(**overrides) -> SampleMetrics:
    data = {
        "index": 0,
        "captured_at": CAPTURED,
        "valid": True,
        "in_service": True,
        "rsrp": -91.0,
        "rsrq": -7.0,
        "sinr": 24.0,
        "rssi": -85.0,
        "earfcn": 38950,
        "band": "B40",
        "bandwidth": 20.0,
        "mcc": 460,
        "mnc": "00",
        "plmn": "46000",
        "ta": 0,
        "call_state": 0,
        "disconnect_cause": -1,
    }
    data.update(overrides)
    return SampleMetrics(**data)


class ParseCellDumpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dump = parse_cell_dump(load_fixture("cellinfo_dump.json"), CAPTURED)

    def test_top_level(self) -> None:
        dump = self.dump
        assert dump is not None
        self.assertTrue(dump.ok)
        self.assertEqual(dump.source, "apk")
        self.assertEqual(dump.version, 2)
        self.assertEqual(dump.sdk, 37)
        self.assertEqual(dump.device, "vivo V2309A")
        self.assertTrue(dump.location_enabled)
        self.assertIsNone(dump.error)
        self.assertEqual(dump.raw_ts, 1765113000123)
        self.assertEqual(len(dump.subs), 2)

    def test_gnss_fix_and_satellites(self) -> None:
        dump = self.dump
        assert dump is not None
        gnss = dump.gnss
        assert gnss is not None
        self.assertTrue(gnss.ok)
        self.assertTrue(gnss.has_fix)
        self.assertEqual(gnss.provider, "gps")
        self.assertAlmostEqual(gnss.latitude or 0.0, 30.123456)
        self.assertAlmostEqual(gnss.longitude or 0.0, 120.123456)
        self.assertAlmostEqual(gnss.altitude or 0.0, 12.3)
        self.assertAlmostEqual(gnss.accuracy_h or 0.0, 4.0)
        self.assertEqual(gnss.satellite_count, 20)
        self.assertEqual(gnss.used_in_fix, 12)
        self.assertAlmostEqual(gnss.max_cn0 or 0.0, 42.0)
        self.assertAlmostEqual(gnss.mean_cn0 or 0.0, 32.0)
        self.assertEqual(gnss.fix_time, "2026-12-07 11:59:58")
        self.assertEqual(len(gnss.satellites), 3)
        self.assertEqual(
            [sat.constellation for sat in gnss.satellites], ["gps", "beidou", "glonass"]
        )
        self.assertEqual(gnss.satellites[0].constellation_label, "GPS")
        self.assertEqual(gnss.satellites[1].constellation_label, "北斗")
        self.assertTrue(gnss.satellites[0].used_in_fix)
        self.assertFalse(gnss.satellites[2].used_in_fix)
        self.assertEqual(gnss.satellite_text, "12/20")
        self.assertEqual(gnss.coordinate_text, "30.123456, 120.123456")
        self.assertEqual(gnss.source, "apk")  # 旧 APK 不带 source，默认按 apk 处理
        self.assertIn("卫星 12/20", gnss.summary())
        counts = gnss.constellation_counts()
        self.assertEqual(counts[0][:2], ("beidou", "北斗"))
        self.assertEqual(sum(item[2] for item in counts), 3)

    def test_gnss_source_is_preserved(self) -> None:
        """1.3.0 起 gnss.source 区分 service / activity / last_known。"""
        dump = parse_cell_dump(
            {
                "ok": True,
                "subs": [{"sub_id": 1, "data_rat": "LTE", "cells": []}],
                "gnss": {
                    "ok": True,
                    "source": "service",
                    "lat": 30.1,
                    "lon": 120.2,
                    "age_s": 1.2,
                    "visible": 0,
                },
            },
            CAPTURED,
        )
        assert dump is not None and dump.gnss is not None
        self.assertEqual(dump.gnss.source, "service")
        self.assertTrue(dump.gnss.has_fix)

    def test_zero_zero_fix_is_treated_as_no_fix(self) -> None:
        dump = parse_cell_dump(
            {
                "ok": True,
                "subs": [{"sub_id": 1, "data_rat": "LTE", "cells": []}],
                "gnss": {"ok": True, "lat": 0.0, "lon": 0.0, "visible": 0},
            },
            CAPTURED,
        )
        assert dump is not None
        assert dump.gnss is not None
        self.assertFalse(dump.gnss.has_fix)
        self.assertTrue(any("(0,0)" in warning for warning in dump.warnings))

    def test_gnss_counts_derived_from_satellites(self) -> None:
        dump = parse_cell_dump(
            {
                "ok": True,
                "subs": [{"sub_id": 1, "data_rat": "LTE", "cells": []}],
                "gnss": {
                    "ok": True,
                    "satellites": [
                        {"constellation": "gps", "svid": 1, "cn0": 40, "used": True},
                        {"constellation": "beidou", "svid": 2, "cn0": 20, "used": False},
                        {"constellation": "bds", "svid": 3, "cn0": 30, "used": True},
                    ],
                },
            },
            CAPTURED,
        )
        assert dump is not None and dump.gnss is not None
        self.assertEqual(dump.gnss.satellite_count, 3)
        self.assertEqual(dump.gnss.used_in_fix, 2)
        self.assertAlmostEqual(dump.gnss.max_cn0 or 0.0, 40.0)
        self.assertAlmostEqual(dump.gnss.mean_cn0 or 0.0, 30.0)
        self.assertEqual(dump.gnss.satellites[2].constellation, "beidou")

    def test_old_apk_without_gnss_is_none(self) -> None:
        payload = load_dump_payload()
        payload.pop("gnss")
        dump = parse_cell_dump(payload, CAPTURED)
        assert dump is not None
        self.assertIsNone(dump.gnss)

    def test_serving_sub_prefers_lte_with_best_rsrp(self) -> None:
        dump = self.dump
        assert dump is not None
        sub = dump.serving_sub()
        assert sub is not None
        self.assertEqual(sub.sub_id, 1)
        self.assertEqual(sub.slot, 0)
        self.assertEqual(sub.carrier, "中国移动")
        self.assertEqual(sub.plmn, "46000")
        self.assertEqual(sub.data_rat, "LTE")
        self.assertTrue(sub.in_service)
        self.assertEqual(sub.channel_number, 39148)
        self.assertEqual(sub.bandwidths_khz, [20000])

    def test_serving_cell_identity(self) -> None:
        dump = self.dump
        assert dump is not None
        cell = dump.serving_cell()
        assert cell is not None
        self.assertEqual(cell.rat, "LTE")
        self.assertTrue(cell.registered)
        self.assertEqual(cell.pci, 42)
        self.assertEqual(cell.ci, 139814401)
        self.assertEqual(cell.enb_id, 139814401 >> 8)
        self.assertEqual(cell.tac, 32160)
        self.assertEqual(cell.earfcn, 39148)
        self.assertEqual(cell.band, "B40")
        self.assertEqual(cell.bandwidth_mhz, 20.0)
        self.assertEqual(cell.mcc, 460)
        self.assertEqual(cell.mnc, "00")
        self.assertEqual(cell.rsrp, -91.0)
        self.assertEqual(cell.rsrq, -7.0)
        self.assertEqual(cell.sinr, 24.0)
        self.assertEqual(cell.ta, 12)
        self.assertFalse(cell.masked)
        self.assertTrue(dump.has_identity)

    def test_neighbors(self) -> None:
        dump = self.dump
        assert dump is not None
        neighbors = dump.neighbors()
        self.assertEqual([cell.pci for cell in neighbors], [43, 57])
        self.assertEqual([cell.rsrp for cell in neighbors], [-101.0, -108.0])
        self.assertEqual(neighbors[1].earfcn, 38950)

    def test_second_sub_is_lte_too(self) -> None:
        dump = self.dump
        assert dump is not None
        sub = dump.subs[1]
        self.assertEqual(sub.sub_id, 2)
        self.assertEqual(sub.plmn, "46001")
        self.assertEqual(sub.serving_cell.pci, 120)

    def test_failed_payload(self) -> None:
        dump = parse_cell_dump({"ok": False, "error": "缺少定位权限", "subs": []}, CAPTURED)
        assert dump is not None
        self.assertFalse(dump.ok)
        self.assertEqual(dump.error, "缺少定位权限")

    def test_failed_payload_without_error_gets_default_reason(self) -> None:
        dump = parse_cell_dump({"ok": False, "subs": []}, CAPTURED)
        assert dump is not None
        self.assertFalse(dump.ok)
        self.assertIn("ok=false", dump.error or "")

    def test_ok_without_subs_is_not_ok(self) -> None:
        dump = parse_cell_dump({"ok": True, "subs": []}, CAPTURED)
        assert dump is not None
        self.assertFalse(dump.ok)
        self.assertIn("SIM", dump.error or "")

    def test_location_off_produces_warning(self) -> None:
        payload = load_dump_payload()
        payload["location_enabled"] = False
        dump = parse_cell_dump(payload, CAPTURED)
        assert dump is not None
        self.assertFalse(dump.location_enabled)
        self.assertTrue(any("定位" in warning for warning in dump.warnings))

    def test_garbage_text_is_none(self) -> None:
        self.assertIsNone(parse_cell_dump("", CAPTURED))
        self.assertIsNone(parse_cell_dump("cat: no such file", CAPTURED))

    def test_dummy_values_are_dropped(self) -> None:
        payload = {
            "ok": True,
            "subs": [
                {
                    "sub_id": 1,
                    "data_rat": "LTE",
                    "data_reg_state": 0,
                    "cells": [
                        {
                            "rat": "LTE",
                            "registered": True,
                            "pci": 42,
                            "ci": 139814401,
                            "earfcn": 39148,
                            "rsrp": 2147483647,
                            "sinr": 2147483647,
                            "tac": 2147483647,
                            "ta": 2147483647,
                        }
                    ],
                }
            ],
        }
        dump = parse_cell_dump(payload, CAPTURED)
        assert dump is not None
        cell = dump.serving_cell()
        assert cell is not None
        self.assertEqual(cell.pci, 42)
        self.assertIsNone(cell.rsrp)
        self.assertIsNone(cell.sinr)
        self.assertIsNone(cell.tac)
        self.assertIsNone(cell.ta)


class ApplyCellDumpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dump = parse_cell_dump(load_fixture("cellinfo_dump.json"), CAPTURED)

    def test_overrides_masked_identity(self) -> None:
        dump = self.dump
        assert dump is not None
        metrics = make_metrics(pci=None, ci=None, enb_id=None, tac=None)
        self.assertTrue(_apply_cell_dump(metrics, dump))
        self.assertEqual(metrics.pci, 42)
        self.assertEqual(metrics.ci, 139814401)
        self.assertEqual(metrics.enb_id, 139814401 >> 8)
        self.assertEqual(metrics.tac, 32160)
        self.assertEqual(metrics.identity_source, "apk")
        self.assertEqual(metrics.sub_id, 1)
        self.assertEqual(metrics.earfcn, 39148)
        self.assertEqual(metrics.band, "B40")
        self.assertEqual(metrics.bandwidth, 20.0)
        self.assertEqual(metrics.mcc, 460)
        self.assertEqual(metrics.mnc, "00")

    def test_neighbors_from_apk(self) -> None:
        dump = self.dump
        assert dump is not None
        metrics = make_metrics(pci=None, ci=None)
        self.assertTrue(_apply_cell_dump(metrics, dump))
        self.assertEqual([n.pci for n in metrics.neighbors], [43, 57])
        self.assertAlmostEqual(metrics.neighbors[0].rsrp or 0.0, -101.0)
        self.assertEqual(metrics.neighbors[1].earfcn, 38950)

    def test_registry_signal_is_kept_when_present(self) -> None:
        dump = self.dump
        assert dump is not None
        metrics = make_metrics(pci=None, ci=None, rsrp=-95.0, sinr=18.0)
        _apply_cell_dump(metrics, dump)
        self.assertEqual(metrics.rsrp, -95.0)
        self.assertEqual(metrics.sinr, 18.0)

    def test_missing_signal_filled_from_apk(self) -> None:
        dump = self.dump
        assert dump is not None
        metrics = make_metrics(
            pci=None, ci=None, rsrp=None, rsrq=None, sinr=None, rssi=None, ta=None
        )
        metrics.valid = False
        _apply_cell_dump(metrics, dump)
        self.assertEqual(metrics.rsrp, -91.0)
        self.assertEqual(metrics.rsrq, -7.0)
        self.assertEqual(metrics.sinr, 24.0)
        self.assertEqual(metrics.rssi, -55.0)
        self.assertEqual(metrics.ta, 12)
        self.assertTrue(metrics.valid)

    def test_signal_falls_back_to_sub_signal(self) -> None:
        dump = parse_cell_dump(
            {
                "ok": True,
                "subs": [
                    {
                        "sub_id": 3,
                        "data_rat": "LTE",
                        "data_reg_state": 0,
                        "signal": {"rsrp": -100.0, "sinr": 5.0},
                        "cells": [{"rat": "LTE", "registered": True, "pci": 5, "earfcn": 1650}],
                    }
                ],
            },
            CAPTURED,
        )
        assert dump is not None
        metrics = make_metrics(pci=None, ci=None, rsrp=None, rsrq=None, sinr=None, rssi=None)
        _apply_cell_dump(metrics, dump)
        self.assertEqual(metrics.rsrp, -100.0)
        self.assertEqual(metrics.sinr, 5.0)
        self.assertEqual(metrics.pci, 5)

    def test_masked_cell_does_not_touch_identity(self) -> None:
        dump = parse_cell_dump(
            {
                "ok": True,
                "subs": [
                    {
                        "sub_id": 1,
                        "data_rat": "LTE",
                        "data_reg_state": 0,
                        "cells": [
                            {"rat": "LTE", "registered": True, "earfcn": 39148, "rsrp": -99.0}
                        ],
                    }
                ],
            },
            CAPTURED,
        )
        assert dump is not None
        metrics = make_metrics(pci=None, ci=None, tac=None, rsrp=-95.0, neighbors=[])
        _apply_cell_dump(metrics, dump)
        self.assertIsNone(metrics.pci)
        self.assertIsNone(metrics.ci)
        self.assertEqual(metrics.identity_source, "registry")
        self.assertEqual(metrics.earfcn, 39148)

    def test_no_serving_cell_returns_false(self) -> None:
        dump = parse_cell_dump(
            {"ok": True, "subs": [{"sub_id": 1, "data_rat": "LTE", "cells": []}]}, CAPTURED
        )
        assert dump is not None
        metrics = make_metrics(pci=None, ci=None)
        self.assertFalse(_apply_cell_dump(metrics, dump))
        self.assertIsNone(metrics.pci)
        self.assertEqual(metrics.identity_source, "registry")


class ExtractMetricsWithDumpTest(unittest.TestCase):
    def test_masked_registry_plus_apk_fills_identity(self) -> None:
        snapshot = parse_registry(load_fixture("registry_vivo_v2309a.txt"))
        dump = parse_cell_dump(load_fixture("cellinfo_dump.json"), snapshot.captured_at)
        assert dump is not None
        metrics = extract_metrics(snapshot, 0, cell_dump=dump)
        assert metrics is not None
        self.assertEqual(metrics.pci, 42)
        self.assertEqual(metrics.ci, 139814401)
        self.assertEqual(metrics.tac, 32160)
        self.assertEqual(metrics.earfcn, 39148)
        self.assertEqual(metrics.band, "B40")
        self.assertEqual(metrics.identity_source, "apk")
        self.assertEqual(metrics.sub_id, 1)
        self.assertEqual([n.pci for n in metrics.neighbors], [43, 57])

    def test_registry_only_keeps_identity_empty(self) -> None:
        snapshot = parse_registry(load_fixture("registry_vivo_v2309a.txt"))
        metrics = extract_metrics(snapshot, 0)
        assert metrics is not None
        self.assertIsNone(metrics.pci)
        self.assertIsNone(metrics.ci)
        self.assertEqual(metrics.identity_source, "registry")


if __name__ == "__main__":
    unittest.main()

    def test_adb_noise_around_json_is_tolerated(self) -> None:
        text = "Broadcast completed: result=0\n" + load_fixture("cellinfo_dump.json") + "\n"
        dump = parse_cell_dump(text, CAPTURED)
        assert dump is not None
        self.assertTrue(dump.ok)
