"""室内扫图采样服务测试：GPS 门控、隔离写入、坐标换算、统计/清理。"""

from __future__ import annotations

import unittest
from typing import Any

from collector.parsers.cellinfo_json import GnssFix
from services.heatmap_scan_service import HeatmapScanError, HeatmapScanService
from services.monitor_service import LiveSnapshot
from tests.db_base import DatabaseTestCase
from tests.indoor_fixtures import IndoorFixture


class HeatmapScanServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fixture = IndoorFixture(self.db, self.project_service, point_count=4)
        corners = [(10.0, 10.0), (389.0, 10.0), (10.0, 289.0), (389.0, 289.0)]
        for index, pixel in enumerate(corners):
            self.fixture.add_anchor(index, pixel, rsrp=-80.0 - index)
        self.fixture.calibration.calibrate(self.fixture.map_id)
        self.service = HeatmapScanService(self.db)
        self.target = self.service.prepare(
            self.fixture.project_id, self.fixture.map_id
        )
        self._tick = 0

    # ------------------------------------------------------------------
    def _snapshot(
        self,
        pixel: tuple[float, float] | None = (200.0, 150.0),
        *,
        lat: float | None = None,
        lon: float | None = None,
        rsrp: float | None = -80.0,
        sinr: float | None = 15.0,
        rsrq: float | None = -10.0,
        accuracy: float | None = 8.0,
        age_s: float | None = 2.0,
        gnss: bool = True,
        fix: bool = True,
    ) -> LiveSnapshot:
        self._tick += 1
        if lat is None or lon is None:
            if pixel is not None and fix:
                lat, lon = self.fixture.pixel_to_lonlat(pixel)
        if not gnss:
            gnss_value = None
        elif fix:
            gnss_value = GnssFix(
                ok=True,
                provider="gps",
                latitude=lat,
                longitude=lon,
                accuracy_h=accuracy,
                age_s=age_s,
                altitude=12.0,
                satellite_count=18,
                used_in_fix=12,
                source="service",
            )
        else:
            gnss_value = GnssFix(ok=False, error="no fix", age_s=age_s)
        return LiveSnapshot(
            serial="device",
            captured_at=f"2026-12-09 11:00:{self._tick:02d}",
            rsrp=rsrp,
            sinr=sinr,
            rsrq=rsrq,
            rssi=-55.0,
            level=4,
            pci=42,
            ci=100,
            enb_id=1000,
            tac=1,
            earfcn=1300,
            band="B3",
            bandwidth=20.0,
            gnss=gnss_value,
        )

    def _count(self, table: str) -> int:
        return int(self.db.query_scalar(f"SELECT COUNT(*) FROM {table}") or 0)

    # ------------------------------------------------------------------
    def test_record_only_writes_heatmap_scan(self) -> None:
        point_count = self._count("t_sample_point")
        trace_count = self._count("t_sample_trace")
        serving_count = self._count("t_lte_serving_cell")
        event_count = self._count("t_rf_event")

        result = self.service.record_snapshot(self._snapshot(), self.target)

        self.assertTrue(result.recorded, result.reason)
        self.assertFalse(result.offmap)
        self.assertAlmostEqual(float(result.x_norm or 0), 200.0 / 399.0, places=4)
        self.assertAlmostEqual(float(result.y_norm or 0), 150.0 / 299.0, places=4)
        self.assertEqual(self._count("t_heatmap_scan"), 1)
        self.assertEqual(self._count("t_sample_point"), point_count)
        self.assertEqual(self._count("t_sample_trace"), trace_count)
        self.assertEqual(self._count("t_lte_serving_cell"), serving_count)
        self.assertEqual(self._count("t_rf_event"), event_count)

        row = self.db.query_one("SELECT * FROM t_heatmap_scan")
        assert row is not None
        self.assertEqual(int(row["project_id"]), self.fixture.project_id)
        self.assertEqual(int(row["map_id"]), self.fixture.map_id)
        self.assertEqual(float(row["rsrp"]), -80.0)
        self.assertIn("position", str(row["raw_json"]))

    def test_gps_and_metric_gating(self) -> None:
        cases = [
            (self._snapshot(gnss=False), "定位"),
            (self._snapshot(fix=False), "GPS"),
            (self._snapshot(lat=0.0, lon=0.0), "(0,0)"),
            (self._snapshot(age_s=301.0), "缓存过旧"),
            (self._snapshot(accuracy=50.0), "精度不足"),
            (self._snapshot(rsrp=None, sinr=None, rsrq=None), "射频指标"),
        ]
        for snapshot, expected in cases:
            result = self.service.record_snapshot(
                snapshot, self.target, max_accuracy_m=20.0
            )
            self.assertFalse(result.recorded, snapshot)
            self.assertIn(expected, result.reason)
        self.assertEqual(self._count("t_heatmap_scan"), 0)

    def test_accuracy_threshold_requires_accuracy(self) -> None:
        result = self.service.record_snapshot(
            self._snapshot(accuracy=None), self.target, max_accuracy_m=10.0
        )
        self.assertFalse(result.recorded)
        self.assertIn("水平精度", result.reason)
        unlimited = self.service.record_snapshot(
            self._snapshot(accuracy=None), self.target, max_accuracy_m=0.0
        )
        self.assertTrue(unlimited.recorded, unlimited.reason)

    def test_offmap_sample_is_kept_and_flagged(self) -> None:
        result = self.service.record_snapshot(
            self._snapshot(pixel=(-120.0, -80.0)), self.target
        )
        self.assertTrue(result.recorded)
        self.assertTrue(result.offmap)
        self.assertIn("不在平面图", result.reason)
        positions = self.service.positions(
            self.fixture.project_id, self.fixture.map_id
        )
        self.assertEqual(len(positions), 1)
        self.assertTrue(positions[0].offmap)

    def test_stats_recent_positions_and_clear(self) -> None:
        self.service.record_snapshot(self._snapshot((100.0, 100.0)), self.target)
        second = self.service.record_snapshot(
            self._snapshot((300.0, 200.0), rsrp=-90.0), self.target
        )
        stats = self.service.stats(self.fixture.project_id, self.fixture.map_id)
        self.assertEqual(stats.sample_count, 2)
        self.assertTrue(stats.first_time)
        self.assertTrue(stats.last_time)
        recent = self.service.recent(self.fixture.project_id, self.fixture.map_id)
        self.assertEqual(len(recent), 2)
        self.assertEqual(int(recent[0]["scan_id"]), int(second.scan_id or 0))
        positions = self.service.positions(
            self.fixture.project_id, self.fixture.map_id
        )
        self.assertEqual(len(positions), 2)
        self.assertTrue(all(not item.offmap for item in positions))

        deleted = self.service.clear_map(self.fixture.project_id, self.fixture.map_id)
        self.assertEqual(deleted, 2)
        self.assertEqual(self._count("t_heatmap_scan"), 0)

    def test_clear_still_works_after_calibration_invalidated(self) -> None:
        self.service.record_snapshot(self._snapshot(), self.target)
        self.fixture.calibration.invalidate(self.fixture.map_id)
        deleted = self.service.clear_map(self.fixture.project_id, self.fixture.map_id)
        self.assertEqual(deleted, 1)
        self.assertEqual(self._count("t_heatmap_scan"), 0)

    def test_capture_uses_persist_false_and_no_point(self) -> None:
        snapshot = self._snapshot()
        calls: dict[str, Any] = {}
        service = self.service

        class FakeMonitor:
            def sample(self, serial=None, **kwargs):
                calls["serial"] = serial
                calls.update(kwargs)
                return snapshot

        capture = service.capture(FakeMonitor(), self.target)  # type: ignore[arg-type]
        self.assertTrue(capture.result.recorded)
        self.assertIs(capture.snapshot, snapshot)
        self.assertIsNone(calls.get("point_id"))
        self.assertFalse(calls.get("persist"))
        self.assertEqual(calls.get("project_id"), self.fixture.project_id)
        self.assertEqual(self._count("t_heatmap_scan"), 1)

    def test_uncalibrated_map_rejected_and_project_cascade(self) -> None:
        fixture = IndoorFixture(
            self.db,
            self.project_service,
            point_count=3,
            project_no="P-SCAN-NOCAL",
        )
        with self.assertRaises(HeatmapScanError) as ctx:
            self.service.prepare(fixture.project_id, fixture.map_id)
        self.assertIn("配准", str(ctx.exception))

        self.service.record_snapshot(self._snapshot(), self.target)
        self.db.execute(
            "DELETE FROM t_project WHERE project_id = ?", (self.fixture.project_id,)
        )
        self.assertEqual(self._count("t_heatmap_scan"), 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
