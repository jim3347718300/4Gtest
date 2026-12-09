"""地图布点服务单测：导入/更换/删除、标记摆放与约束、预留接口。"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from db.exceptions import DuplicateRecordError, RecordNotFoundError
from services.map_service import (
    CAD_IMPORT_HINT,
    MapError,
    MapFormatError,
    MapNotSupportedError,
    MapService,
    probe_image,
)
from services.indoor_geometry import SimilarityTransform
from services.point_template_service import PointTemplateService, TemplateSet
from tests.db_base import DatabaseTestCase
from tests.map_fixtures import PNG_MAGIC, make_png


class MapServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.maps = MapService(self.db)
        self.points = PointTemplateService(self.db)
        self.project_id = self.create_project("P-MAP")
        self.points.initialize(self.project_id, ["1F", "2F"], TemplateSet())

    # ------------------------------------------------------------------
    def _points(self, floor: str = "1F"):
        return list(self.points.list_points(self.project_id, floor))

    def _floor_point(self, floor: str = "1F", index: int = 0):
        return self._points(floor)[index]

    def _import(self, floor: str = "1F", width: int = 40, height: int = 30):
        return self.maps.import_floor_map(
            self.project_id, floor, make_png(width, height), original_name=f"{floor}.png"
        )

    # ------------------------------------------------------------------
    # 平面图导入
    # ------------------------------------------------------------------
    def test_import_floor_map_stores_metadata(self) -> None:
        result = self._import("1f")
        self.assertEqual(result.floor, "1F")
        self.assertEqual((result.width, result.height), (40, 30))
        self.assertEqual(len(result.sha256), 64)
        self.assertFalse(result.replaced)
        self.assertIn("已导入 1F", result.summary())

        layer = self.maps.floor_map(self.project_id, "1F")
        self.assertIsNotNone(layer)
        assert layer is not None
        self.assertNotIn("image_data", layer.keys())  # 列表查询不能带 BLOB
        self.assertEqual(int(layer["image_width"]), 40)
        self.assertEqual(int(layer["byte_size"]), len(make_png(40, 30)))

        payload = self.maps.load_map_image(result.map_id)
        self.assertTrue(payload.data.startswith(PNG_MAGIC))
        self.assertEqual((payload.width, payload.height), (40, 30))

        self.assertEqual(self.maps.floors_with_map(self.project_id), {"1F": result.map_id})
        self.assertEqual(len(self.maps.list_floor_maps(self.project_id)), 1)

    def test_duplicate_import_and_replace_keeps_markers(self) -> None:
        first = self._import()
        marker_id = self.maps.place_marker(
            first.map_id, int(self._floor_point()["point_id"]), 0.25, 0.5
        )
        with self.assertRaises(DuplicateRecordError):
            self._import()
        replaced = self.maps.import_floor_map(
            self.project_id, "1F", make_png(60, 50), replace=True, original_name="new.png"
        )
        self.assertEqual(replaced.map_id, first.map_id)
        self.assertTrue(replaced.replaced)
        self.assertEqual(len(self.maps.markers(first.map_id)), 1)
        marker = self.maps.markers(first.map_id)[0]
        self.assertEqual(int(marker["marker_id"]), marker_id)
        self.assertAlmostEqual(float(marker["x_norm"]), 0.25)

    def test_import_rejects_invalid_images_and_sizes(self) -> None:
        with self.assertRaises(MapFormatError):
            self.maps.import_floor_map(self.project_id, "1F", b"not an image")
        with self.assertRaises(MapFormatError):
            self.maps.import_floor_map(self.project_id, "1F", b"")
        with mock.patch("services.map_service.MAX_MAP_EDGE", 32):
            with self.assertRaises(MapError):
                self._import("1F", 40, 30)
        with mock.patch("services.map_service.MAX_MAP_BYTES", 64):
            with self.assertRaises(MapError):
                self._import("1F", 40, 30)

    def test_import_requires_editable_project(self) -> None:
        self.project_service.start_testing(self.project_id)
        self.project_service.complete_project(self.project_id)
        with self.assertRaises(MapError):
            self._import()
        self.assertIsNone(self.maps.floor_map(self.project_id, "1F"))

    # ------------------------------------------------------------------
    # 标记
    # ------------------------------------------------------------------
    def test_place_marker_upsert_progress_and_validation(self) -> None:
        result = self._import()
        point = self._floor_point("1F", 0)
        marker_id = self.maps.place_marker(
            result.map_id, int(point["point_id"]), 0.0, 1.0, note="靠窗"
        )
        self.assertGreater(marker_id, 0)
        progress = self.maps.marker_progress(self.project_id, "1F")
        self.assertEqual((progress.total, progress.placed), (12, 1))
        self.assertEqual(progress.summary(), "已布点 1/12")
        self.assertAlmostEqual(progress.ratio, 1 / 12)

        # 重复摆放 = 移动，不会产生第二条记录
        again = self.maps.place_marker(result.map_id, int(point["point_id"]), 0.5, 0.5)
        self.assertEqual(again, marker_id)
        self.assertEqual(len(self.maps.markers(result.map_id)), 1)

        with self.assertRaises(MapError):
            self.maps.place_marker(result.map_id, int(point["point_id"]), 1.2, 0.5)
        with self.assertRaises(MapError):
            self.maps.place_marker(result.map_id, int(point["point_id"]), 0.5, -0.1)
        other_floor = self._floor_point("2F", 0)
        with self.assertRaises(MapError):
            self.maps.place_marker(result.map_id, int(other_floor["point_id"]), 0.5, 0.5)
        with self.assertRaises(RecordNotFoundError):
            self.maps.place_marker(result.map_id, 999999, 0.5, 0.5)

    def test_move_and_remove_marker(self) -> None:
        result = self._import()
        point_id = int(self._floor_point()["point_id"])
        marker_id = self.maps.place_marker(result.map_id, point_id, 0.1, 0.2)
        self.assertEqual(self.maps.move_marker(marker_id, 0.8, 0.9), 1)
        marker = self.maps.markers(result.map_id)[0]
        self.assertAlmostEqual(float(marker["x_norm"]), 0.8)
        self.assertAlmostEqual(float(marker["y_norm"]), 0.9)
        with self.assertRaises(MapError):
            self.maps.move_marker(marker_id, 2.0, 0.5)
        self.assertEqual(self.maps.remove_marker(marker_id), 1)
        self.assertEqual(self.maps.markers(result.map_id), [])
        with self.assertRaises(RecordNotFoundError):
            self.maps.remove_marker(marker_id)

    def test_delete_floor_map_cascades_markers(self) -> None:
        result = self._import()
        for row in self._points("1F")[:2]:
            self.maps.place_marker(result.map_id, int(row["point_id"]), 0.3, 0.3)
        deleted = self.maps.delete_floor_map(result.map_id)
        self.assertEqual(deleted.markers, 2)
        self.assertIn("2 个", deleted.summary())
        self.assertIsNone(self.maps.floor_map(self.project_id, "1F"))
        self.assertEqual(self.maps.marker_progress(self.project_id, "1F").placed, 0)
        self.assertEqual(self.db.query_scalar("SELECT COUNT(*) FROM t_point_marker"), 0)

    def test_marker_points_feeds_point_table(self) -> None:
        result = self._import()
        first = self._floor_point("1F", 0)
        self.maps.place_marker(result.map_id, int(first["point_id"]), 0.5, 0.5)
        index = self.maps.marker_points(self.project_id)
        self.assertIn(int(first["point_id"]), index)
        self.assertEqual(
            str(index[int(first["point_id"])]["point_name"]), str(first["point_name"])
        )

    # ------------------------------------------------------------------
    # 文件入口 / 预留接口
    # ------------------------------------------------------------------
    def test_import_pdf_rendered_png_keeps_source_format(self) -> None:
        result = self.maps.import_floor_map(
            self.project_id,
            "1F",
            make_png(30, 20),
            source_format="pdf",
            source_page=2,
            page_count=3,
            render_meta={"renderer": "pypdfium2", "scale": 2.0},
        )
        self.assertEqual(result.source_format, "pdf")
        self.assertEqual(result.page_count, 3)
        layer = self.maps.floor_map(self.project_id, "1F")
        assert layer is not None
        self.assertEqual(str(layer["source_format"]), "pdf")
        self.assertEqual(int(layer["source_page"]), 2)
        self.assertIn("pypdfium2", str(layer["render_meta"]))
        self.assertEqual(str(result.summary()).count("第 3 页"), 1)

    def test_import_layer_file_paths(self) -> None:
        png_path = self.db_path.parent / "1f.png"
        png_path.write_bytes(make_png(20, 10))
        result = self.maps.import_layer_file(self.project_id, "1F", png_path)
        self.assertEqual(result.source_format, "png")
        self.assertEqual(result.layer_name, "平面图")

        dxf = self.db_path.parent / "plan.dxf"
        dxf.write_text("0\nSECTION\n", encoding="utf-8")
        with self.assertRaises(MapNotSupportedError) as ctx:
            self.maps.import_layer_file(self.project_id, "1F", dxf)
        self.assertIn("另存为", str(ctx.exception))

        pdf = self.db_path.parent / "plan.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")
        with self.assertRaises(MapNotSupportedError):
            self.maps.import_layer_file(self.project_id, "2F", pdf)

        txt = self.db_path.parent / "plan.txt"
        txt.write_text("x", encoding="utf-8")
        with self.assertRaises(MapNotSupportedError):
            self.maps.import_layer_file(self.project_id, "2F", txt)

        with self.assertRaises(MapError):
            self.maps.import_layer_file(self.project_id, "2F", self.db_path.parent / "nope.png")

    def test_georeference_round_trip_and_anchor(self) -> None:
        result = self._import()
        transform = SimilarityTransform(
            a=2.0,
            b=0.0,
            tx=(40 - 1) / 2.0,
            ty=(30 - 1) / 2.0,
            origin_lat=30.0,
            origin_lon=120.0,
            image_width=40,
            image_height=30,
        )
        self.maps.set_georeference(
            result.map_id,
            srid=4326,
            transform=json.dumps(transform.to_payload()),
            geo_bounds="119.9,29.9,120.1,30.1",
            scale_factor=transform.scale_m_per_px,
            scale_unit="m",
        )
        layer = self.maps.floor_map(self.project_id, "1F")
        assert layer is not None
        self.assertEqual(int(layer["srid"]), 4326)
        self.assertAlmostEqual(float(layer["scale_factor"]), 0.5)
        east, north = self.maps.normalized_to_world(result.map_id, 0.5, 0.5)
        self.assertAlmostEqual(east, 0.0, places=6)
        self.assertAlmostEqual(north, 0.0, places=6)
        lon, lat = self.maps.normalized_to_geo(result.map_id, 0.5, 0.5)
        self.assertAlmostEqual(lon, 120.0, places=6)
        self.assertAlmostEqual(lat, 30.0, places=6)

        self.maps.upsert_anchor(
            result.map_id, "1:窗口", 0.1, 0.2, world_x=1.0, world_y=2.0, lon=120.01, lat=30.01
        )
        anchors = self.maps.anchors(result.map_id)
        self.assertEqual(len(anchors), 1)
        self.assertEqual(str(anchors[0]["anchor_name"]), "1:窗口")
        self.assertAlmostEqual(float(anchors[0]["world_x"]), 1.0)

        self.maps.clear_georeference(result.map_id)
        layer = self.maps.floor_map(self.project_id, "1F")
        assert layer is not None
        self.assertIsNone(layer["transform"])
        self.assertEqual(self.maps.anchors(result.map_id), [])
        with self.assertRaises(MapError):
            self.maps.normalized_to_geo(result.map_id, 0.5, 0.5)
        with self.assertRaises(MapError):
            self.maps.set_georeference(result.map_id, transform="{bad json")

    def test_replace_map_invalidates_georeference_and_anchors(self) -> None:
        result = self._import()
        transform = SimilarityTransform(
            a=2.0,
            b=0.0,
            tx=0.0,
            ty=0.0,
            origin_lat=30.0,
            origin_lon=120.0,
            image_width=40,
            image_height=30,
        )
        self.maps.set_georeference(
            result.map_id,
            transform=json.dumps(transform.to_payload()),
            scale_factor=0.5,
            scale_unit="m",
        )
        self.maps.upsert_anchor(result.map_id, "1:窗口", 0.1, 0.2, lon=120.1, lat=30.1)
        self.maps.import_floor_map(
            self.project_id,
            "1F",
            make_png(60, 50),
            replace=True,
        )
        layer = self.maps.floor_map(self.project_id, "1F")
        assert layer is not None
        self.assertIsNone(layer["transform"])
        self.assertIsNone(layer["scale_factor"])
        self.assertEqual(self.maps.anchors(result.map_id), [])

    def test_probe_image_rejects_unknown_data(self) -> None:
        self.assertEqual(probe_image(make_png(3, 2)), ("png", 3, 2))
        with self.assertRaises(MapFormatError):
            probe_image(b"")
        with self.assertRaises(MapFormatError):
            probe_image(b"GIF89a")
        with self.assertRaises(MapFormatError):
            probe_image(b"II*\x00" + b"\x00" * 16)
        self.assertIn("另存为", CAD_IMPORT_HINT)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

