"""室内 GPS 基点配准测试：最少点数、相似变换回算、异常剔除、失效与 stale。"""

from __future__ import annotations

import unittest

from services.indoor_calibration_service import IndoorCalibrationError
from tests.db_base import DatabaseTestCase
from tests.indoor_fixtures import IndoorFixture


class IndoorCalibrationServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fixture = IndoorFixture(self.db, self.project_service, point_count=5)
        self.maps = self.fixture.map_service
        self.service = self.fixture.calibration

    def _corners(self) -> list[tuple[float, float]]:
        return [(10.0, 10.0), (389.0, 10.0), (10.0, 289.0), (389.0, 289.0)]

    def _add_four_anchors(self) -> None:
        for index, pixel in enumerate(self._corners()):
            self.fixture.add_anchor(index, pixel, rsrp=-80.0 - index)

    # ------------------------------------------------------------------
    def test_requires_three_anchors(self) -> None:
        self.fixture.add_anchor(0, (10.0, 10.0))
        self.fixture.add_anchor(1, (389.0, 10.0))
        with self.assertRaises(IndoorCalibrationError):
            self.service.calibrate(self.fixture.map_id)
        layer = self.maps.floor_map(self.fixture.project_id, "1F")
        assert layer is not None
        self.assertIsNone(layer["transform"])

    def test_calibration_round_trip_and_snapshot(self) -> None:
        self._add_four_anchors()
        report = self.service.calibrate(self.fixture.map_id)
        self.assertTrue(report.configured)
        self.assertEqual(report.used_count, 4)
        self.assertEqual(report.quality, "良好")
        self.assertLess(report.rms_m or 99, 0.5)
        self.assertGreater(report.scale_m_per_px or 0, 0.1)

        layer = self.maps.floor_map(self.fixture.project_id, "1F")
        assert layer is not None
        self.assertEqual(int(layer["srid"]), 4326)
        self.assertIsNotNone(layer["transform"])
        anchors = self.maps.anchors(self.fixture.map_id)
        self.assertEqual(len(anchors), 4)
        self.assertTrue(all(":" in str(row["anchor_name"]) for row in anchors))

        # 每个基点回算后应落回原像素附近（局部经纬度近似误差 < 0.5m）。
        for index, pixel in enumerate(self._corners()):
            expected_lat, expected_lon = self.fixture.pixel_to_lonlat(pixel)
            point = self.fixture.point(index)
            marker = self.maps.marker_points(self.fixture.project_id)[int(point["point_id"])]
            lon, lat = self.maps.normalized_to_geo(
                self.fixture.map_id,
                float(marker["x_norm"]),
                float(marker["y_norm"]),
            )
            self.assertAlmostEqual(lon, expected_lon, places=5)
            self.assertAlmostEqual(lat, expected_lat, places=5)

        status = self.service.status(self.fixture.map_id)
        self.assertTrue(status.configured)
        self.assertIn("配准", status.summary())

    def test_outlier_is_rejected_with_at_least_four(self) -> None:
        self._add_four_anchors()
        # 第 5 个基点：图上在正确位置，但 GPS 故意偏 200m 以上。
        pixel = (200.0, 150.0)
        expected_lat, expected_lon = self.fixture.pixel_to_lonlat(pixel)
        self.fixture.place_marker(4, pixel)
        self.fixture.mark_anchor(4, True)
        self.fixture.add_trace(
            4,
            lat=expected_lat + 0.003,
            lon=expected_lon + 0.003,
            sample_time="2026-12-09 10:10:00",
        )
        report = self.service.calibrate(self.fixture.map_id)
        self.assertEqual(report.rejected_count, 1)
        self.assertEqual(report.used_count, 4)
        self.assertEqual(len(self.maps.anchors(self.fixture.map_id)), 4)

    def test_anchor_move_invalidates_calibration(self) -> None:
        self._add_four_anchors()
        self.service.calibrate(self.fixture.map_id)
        marker_id = self.fixture.marker_id(0)
        self.maps.move_marker(marker_id, 0.2, 0.2)
        layer = self.maps.floor_map(self.fixture.project_id, "1F")
        assert layer is not None
        self.assertIsNone(layer["transform"])
        self.assertEqual(self.maps.anchors(self.fixture.map_id), [])

    def test_non_anchor_move_keeps_calibration(self) -> None:
        self._add_four_anchors()
        self.service.calibrate(self.fixture.map_id)
        non_anchor = self.fixture.place_marker(4, (200.0, 150.0))
        self.maps.move_marker(non_anchor, 0.6, 0.6)
        layer = self.maps.floor_map(self.fixture.project_id, "1F")
        assert layer is not None
        self.assertIsNotNone(layer["transform"])

    def test_toggle_anchor_invalidates_calibration(self) -> None:
        self._add_four_anchors()
        self.service.calibrate(self.fixture.map_id)
        self.fixture.mark_anchor(0, False)
        layer = self.maps.floor_map(self.fixture.project_id, "1F")
        assert layer is not None
        self.assertIsNone(layer["transform"])

    def test_collinear_anchors_rejected(self) -> None:
        pixels = [(10.0, 150.0), (200.0, 150.0), (389.0, 150.0)]
        for index, pixel in enumerate(pixels):
            self.fixture.add_anchor(index, pixel)
        with self.assertRaises(IndoorCalibrationError):
            self.service.calibrate(self.fixture.map_id)

    def test_status_flags_newer_gps_as_stale(self) -> None:
        self._add_four_anchors()
        self.service.calibrate(self.fixture.map_id)
        pixel = self._corners()[0]
        self.fixture.add_trace(0, pixel, sample_time="2099-01-01 00:00:00")
        status = self.service.status(self.fixture.map_id)
        self.assertTrue(status.configured)
        self.assertTrue(status.stale)
        self.assertIn("更新", status.summary())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
