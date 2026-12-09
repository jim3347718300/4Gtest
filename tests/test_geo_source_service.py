"""离线地理源 / 轨迹投影服务测试（schema v5）。"""

from __future__ import annotations

import unittest

from db.dao.sample_trace_dao import SampleTraceDAO
from db.dao.test_session_dao import TestSessionDAO
from services.coords import wgs84_to_gcj02
from services.geo_source_service import GeoSourceService
from tests.db_base import DatabaseTestCase


class GeoSourceServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.create_project("P-GEO")
        self.point_id = self.add_point(self.project_id, "1F", "大厅")
        self.session_id = TestSessionDAO(self.db).create(
            self.project_id, "地理轨迹", "2026-12-09 09:00:00"
        )
        self.trace_dao = SampleTraceDAO(self.db)
        self.trace_dao.insert_many(
            [
                {
                    "session_id": self.session_id,
                    "project_id": self.project_id,
                    "point_id": self.point_id,
                    "sample_time": "2026-12-09 09:00:01",
                    "rsrp": -90.0,
                    "latitude": 30.1000,
                    "longitude": 120.2000,
                },
                {
                    "session_id": self.session_id,
                    "project_id": self.project_id,
                    "point_id": self.point_id,
                    "sample_time": "2026-12-09 09:00:02",
                    "rsrp": -95.0,
                    "latitude": 30.1010,
                    "longitude": 120.2010,
                },
            ]
        )
        self.service = GeoSourceService(self.db)

    def test_source_crud_and_bounds_parsing(self) -> None:
        geo_id = self.service.save_source(
            self.project_id,
            {
                "source_name": "园区底图",
                "source_kind": "wgs84",
                "file_path": "maps/site.png",
                "bounds": "30.09,120.19,30.11,120.21",
                "remark": "离线",
            },
        )
        self.assertGreater(geo_id, 0)
        row = self.service.require_source(geo_id)
        self.assertEqual(row["source_kind"], "wgs84")
        bounds = self.service.parse_bounds(row["bounds_json"])
        assert bounds is not None
        self.assertAlmostEqual(bounds["min_lat"], 30.09)
        self.assertAlmostEqual(bounds["max_lon"], 120.21)

        self.assertEqual(
            self.service.save_source(
                self.project_id,
                {
                    "source_name": "园区底图",
                    "source_kind": "gcj02",
                    "file_path": "maps/site.png",
                    "bounds": {
                        "min_lat": 30.095,
                        "min_lon": 120.195,
                        "max_lat": 30.105,
                        "max_lon": 120.205,
                    },
                },
            ),
            geo_id,
        )
        self.assertEqual(self.service.require_source(geo_id)["source_kind"], "gcj02")
        self.assertEqual(len(self.service.list_sources(self.project_id)), 1)

        with self.assertRaises(ValueError):
            self.service.save_source(
                self.project_id,
                {"source_name": "", "source_kind": "wgs84"},
            )
        with self.assertRaises(ValueError):
            self.service.save_source(
                self.project_id,
                {"source_name": "坏坐标系", "source_kind": "mars"},
            )
        with self.assertRaises(ValueError):
            self.service.save_source(
                self.project_id,
                {"source_name": "图片", "source_kind": "image"},
            )
        with self.assertRaises(ValueError):
            self.service.parse_bounds("1,2,3")

        self.assertEqual(self.service.delete_source(geo_id), 1)
        self.assertEqual(self.service.list_sources(self.project_id), [])
    def test_project_points_auto_bounds(self) -> None:
        rows = self.service.trace_rows(self.project_id)
        self.assertEqual(len(rows), 2)
        projected = self.service.project_points(rows, "wgs84")
        self.assertEqual(len(projected.points), 2)
        self.assertEqual(projected.skipped, 0)
        assert projected.bounds is not None
        self.assertLess(projected.bounds["min_lat"], projected.bounds["max_lat"])
        first, second = projected.points
        self.assertLess(first["x_norm"], second["x_norm"])
        self.assertGreater(first["y_norm"], second["y_norm"])
        self.assertEqual(first["point_label"], "1F 大厅")
        self.assertAlmostEqual(first["latitude"], 30.1)

    def test_project_points_with_gcj02_bounds(self) -> None:
        low = wgs84_to_gcj02(30.0995, 120.1995)
        high = wgs84_to_gcj02(30.1015, 120.2015)
        assert low is not None and high is not None
        bounds = {
            "min_lat": low[0],
            "min_lon": low[1],
            "max_lat": high[0],
            "max_lon": high[1],
        }
        projected = self.service.project_points(
            self.service.trace_rows(self.project_id),
            "gcj02",
            bounds=bounds,
        )
        # GCJ-02 偏移量很小，两个点仍应落在范围内
        self.assertEqual(len(projected.points), 2)
        for point in projected.points:
            self.assertGreaterEqual(point["x_norm"], 0.0)
            self.assertLessEqual(point["x_norm"], 1.0)
            self.assertGreaterEqual(point["y_norm"], 0.0)
            self.assertLessEqual(point["y_norm"], 1.0)

    def test_project_points_out_of_bounds_are_skipped(self) -> None:
        bounds = {
            "min_lat": 31.0,
            "min_lon": 121.0,
            "max_lat": 31.01,
            "max_lon": 121.01,
        }
        projected = self.service.project_points(
            self.service.trace_rows(self.project_id),
            "wgs84",
            bounds=bounds,
        )
        self.assertEqual(projected.points, [])
        self.assertEqual(projected.skipped, 2)

    def test_source_image_path_relative_to_app_root(self) -> None:
        path = self.service.source_image_path({"file_path": "maps/site.png"})
        assert path is not None
        self.assertTrue(path.is_absolute())
        self.assertIn("maps", str(path))
        self.assertTrue(str(path).endswith("site.png"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

