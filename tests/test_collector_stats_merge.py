"""统计汇总与聚合入库模型测试（MAD 剔除、众数、邻区候选判定）。"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta

from collector.merge import (
    NeighborSample,
    SampleMetrics,
    aggregate_neighbors,
    aggregate_point,
    aggregate_serving,
    missing_fields,
)
from collector.stats import drop_outliers, mode_of, summarize

BASE_TIME = datetime(2026, 12, 7, 11, 0, 0)


def metrics(second: int, **overrides) -> SampleMetrics:
    data = {
        "index": second,
        "captured_at": BASE_TIME + timedelta(seconds=second),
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
    }
    data.update(overrides)
    return SampleMetrics(**data)


class StatsTest(unittest.TestCase):
    def test_summarize_basic(self) -> None:
        summary = summarize([-80, -90, -100])
        self.assertEqual(summary.count, 3)
        self.assertEqual(summary.avg, -90.0)
        self.assertEqual(summary.min, -100.0)
        self.assertEqual(summary.max, -80.0)
        self.assertAlmostEqual(summary.std, 8.16, places=2)

    def test_outlier_dropped(self) -> None:
        kept, dropped = drop_outliers([-90, -91, -89, -90, -120])
        self.assertEqual(dropped, [-120.0])
        self.assertEqual(len(kept), 4)
        summary = summarize([-90, -91, -89, -90, -120])
        self.assertEqual(summary.dropped, 1)
        self.assertEqual(summary.avg, -90.0)

    def test_none_and_nan_ignored(self) -> None:
        summary = summarize([None, -90, float("nan")])
        self.assertEqual(summary.count, 1)
        self.assertEqual(summarize([]), summarize([]))
        self.assertEqual(summarize([]).count, 0)
        self.assertIsNone(summarize([]).avg)

    def test_mode_of(self) -> None:
        self.assertEqual(mode_of([None, "B40", "B40", "B3"]), "B40")
        self.assertIsNone(mode_of([None, None]))


class MaskedAggregationTest(unittest.TestCase):
    def test_single_row_with_stats(self) -> None:
        samples = [
            metrics(0, rsrp=-91.0),
            metrics(1, rsrp=-93.0),
            metrics(2, rsrp=-89.0, sinr=22.0),
        ]
        rows, stats = aggregate_serving(samples, point_id=7, meta={"device": {"model": "V2309A"}})
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.point_id, 7)
        self.assertEqual(row.sample_count, 3)
        self.assertEqual(row.rsrp, -91.0)
        self.assertEqual(row.rsrq, -7.0)
        self.assertEqual(row.sinr, 23.33)
        self.assertEqual(row.band, "B40")
        self.assertEqual(row.earfcn_dl, 38950)
        self.assertEqual(row.earfcn_ul, 38950)
        self.assertIsNone(row.pci)
        self.assertIsNone(row.ci)
        self.assertEqual(row.mnc, "00")
        self.assertEqual(row.network_mode, "LTE")
        self.assertEqual(stats["rsrp"]["count"], 3)
        raw = json.loads(row.raw_json)
        self.assertIn("pci", raw["missing"])
        self.assertEqual(len(raw["series"]), 3)
        self.assertEqual(raw["meta"]["device"]["model"], "V2309A")

    def test_no_neighbor_rows_when_masked(self) -> None:
        samples = [metrics(0, neighbors=[NeighborSample(pci=None, earfcn=38950, rsrp=-100.0)])]
        self.assertEqual(aggregate_neighbors(samples, point_id=7), [])

    def test_missing_fields(self) -> None:
        missing = missing_fields([metrics(0), metrics(1)])
        for field in ("pci", "ci", "enb_id", "tac", "neighbors.pci", "prb_count", "tx_power"):
            self.assertIn(field, missing)

    def test_invalid_samples_excluded(self) -> None:
        samples = [metrics(0, valid=False, rsrp=None), metrics(1)]
        rows, _ = aggregate_serving(samples, point_id=7)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].sample_count, 1)


class OpenAggregationTest(unittest.TestCase):
    def test_neighbor_candidate(self) -> None:
        neighbors = [
            NeighborSample(pci=43, earfcn=1300, rsrp=-104.0, rsrq=-12.0),
            NeighborSample(pci=50, earfcn=1300, rsrp=-115.0, rsrq=-15.0),
        ]
        samples = [
            metrics(index, pci=42, earfcn=1300, band="B3", neighbors=neighbors) for index in range(3)
        ]
        rows = aggregate_neighbors(samples, point_id=9, serving_earfcn=1300)
        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first.pci, 43)
        self.assertEqual(first.band, "B3")
        self.assertEqual(first.is_same_freq, 1)
        self.assertEqual(first.is_handover_candidate, 1)
        self.assertEqual(first.priority, 1)
        second = rows[1]
        self.assertEqual(second.pci, 50)
        self.assertEqual(second.is_handover_candidate, 0)
        self.assertEqual(json.loads(second.raw_json)["occurrence"], 1.0)

    def test_serving_split_by_pci(self) -> None:
        samples = [
            metrics(0, pci=42, ci=139814401, enb_id=546150, earfcn=1300, band="B3"),
            metrics(1, pci=42, ci=139814401, enb_id=546150, earfcn=1300, band="B3"),
            metrics(2, pci=43, ci=139814402, enb_id=546150, earfcn=1300, band="B3"),
        ]
        serving_rows, neighbor_rows, stats = aggregate_point(samples, point_id=9)
        self.assertEqual(len(serving_rows), 2)
        self.assertEqual({row.pci for row in serving_rows}, {42, 43})
        self.assertEqual(sum(row.sample_count or 0 for row in serving_rows), 3)
        self.assertEqual(neighbor_rows, [])
        self.assertEqual(stats["rsrp"]["count"], 3)


if __name__ == "__main__":
    unittest.main()
