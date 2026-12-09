"""工程包（.4gproj）导入导出单测。

覆盖：工程隔离、附件打包、主键/外键与轨迹 JSON 重映射、工程编号冲突、
状态归一化、缺失附件、篡改校验、Zip Slip 和导入失败回滚。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path

from collector.photo_capture import DIRECTION_ORDER
from db.dao.test_session_dao import TestSessionDAO
from db.database import SCHEMA_VERSION
from services.map_service import MapService
from services.point_template_service import PointTemplateService, TemplateSet
from services.project_archive_service import (
    ARCHIVE_FORMAT,
    ARCHIVE_FORMAT_VERSION,
    DATABASE_MEMBER,
    ProjectArchiveError,
    ProjectArchiveService,
)
from tests.db_base import DatabaseTestCase
from tests.map_fixtures import make_png


class ProjectArchiveServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.db_path.parent
        self.service = ProjectArchiveService(self.db, root_dir=self.root)
        self.maps = MapService(self.db)
        self._populate()

    # ------------------------------------------------------------------
    # 测试数据
    # ------------------------------------------------------------------
    def _insert(self, table: str, **values) -> int:
        columns = list(values)
        sql = (
            f"INSERT INTO {table} ({', '.join(columns)}) "
            f"VALUES ({', '.join(':' + name for name in columns)})"
        )
        cursor = self.db.execute(sql, values)
        return int(cursor.lastrowid or 0)

    def _write(self, relative: Path, data: bytes) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def _populate(self) -> None:
        self.project_id = self.create_project("P-ARCHIVE", site_name="归档站点")
        point_service = PointTemplateService(self.db)
        point_service.initialize(self.project_id, ["1F"], TemplateSet())
        points = self.project_service.list_points(self.project_id, "1F")
        first = points[0]
        self.point_id = int(first["point_id"])
        self.point_name = str(first["point_name"])
        self.point_floor = str(first["floor"])
        self.project_service.set_point_status(self.point_id, "testing")
        self.project_service.start_testing(self.project_id)

        # 四周照片（真实文件 + 数据库行）
        self.photo_files: list[Path] = []
        photo_dir = (
            Path("photos")
            / "P-ARCHIVE"
            / self.point_floor
            / f"p{self.point_id}_{self.point_name}"
        )
        for seq, direction in enumerate(DIRECTION_ORDER, start=1):
            data = f"photo-{seq}-{direction}".encode("utf-8")
            relative = photo_dir / f"{seq}_{direction}.jpg"
            self._write(relative, data)
            self.photo_files.append(relative)
            self._insert(
                "t_point_photo",
                point_id=self.point_id,
                seq=seq,
                direction=direction,
                heading=90.0,
                in_range=1,
                file_path=relative.as_posix(),
                file_name=relative.name,
                mime_type="image/jpeg",
                byte_size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                captured_at="2026-12-09 10:00:00",
                compass_ok=1,
            )

        # 内嵌平面图 + 标记；外链地图文件
        self.blob_map_id = self.maps.import_floor_map(
            self.project_id, self.point_floor, make_png(120, 80)
        ).map_id
        self.marker_id = self.maps.place_marker(
            self.blob_map_id, self.point_id, 0.25, 0.5
        )
        map_data = make_png(20, 10)
        self.map_relative = Path("map_assets") / "P-ARCHIVE" / "site.png"
        self._write(self.map_relative, map_data)
        self.file_map_id = self._insert(
            "t_map_layer",
            project_id=self.project_id,
            floor="2F",
            layer_name="外链图",
            source_format="png",
            storage_kind="file",
            file_path=self.map_relative.as_posix(),
            original_name="site.png",
            image_width=20,
            image_height=10,
            byte_size=len(map_data),
            sha256=hashlib.sha256(map_data).hexdigest(),
        )
        self._insert(
            "t_map_anchor",
            map_id=self.blob_map_id,
            anchor_name="A",
            x_norm=0.1,
            y_norm=0.1,
        )
        self.scan_id = self._insert(
            "t_heatmap_scan",
            project_id=self.project_id,
            map_id=self.blob_map_id,
            sample_time="2026-12-09 09:59:59",
            latitude=30.123456,
            longitude=120.123456,
            rsrp=-88.0,
            pci=42,
            earfcn=1300,
            band="B3",
        )

        # 射频 / 性能 / 语音 / GNSS / 工参 / 地理源
        sample_time = "2026-12-09 10:00:00"
        self._insert(
            "t_lte_serving_cell",
            point_id=self.point_id,
            sample_time=sample_time,
            network_mode="LTE",
            pci=42,
            earfcn_dl=1300,
            band="B3",
            rsrp=-90.0,
        )
        self._insert(
            "t_lte_neighbor_cell",
            point_id=self.point_id,
            sample_time=sample_time,
            pci=43,
            earfcn=1300,
            rsrp=-105.0,
        )
        self._insert(
            "t_performance_test",
            point_id=self.point_id,
            ping_avg=22.0,
            download_speed=88.0,
            upload_speed=16.0,
            test_time=sample_time,
        )
        self._insert(
            "t_voice_call_test",
            point_id=self.point_id,
            call_index=1,
            call_duration=30.0,
            call_quality=5.0,
            call_result="connected",
            test_time=sample_time,
        )
        self.gnss_id = self._insert(
            "t_gnss_sample",
            point_id=self.point_id,
            sample_time=sample_time,
            provider="gps",
            latitude=30.123456,
            longitude=120.123456,
            satellite_count=18,
            used_in_fix=11,
            source="apk",
        )
        self._insert(
            "t_gnss_satellite",
            gnss_id=self.gnss_id,
            constellation="gps",
            svid=3,
            cn0=41.0,
            used_in_fix=1,
        )
        self.site_cell_id = self._insert(
            "t_site_cell",
            project_id=self.project_id,
            site_name="A 站",
            cell_name="A-1",
            pci=42,
            ci=139814401,
            earfcn=1300,
            band="B3",
        )
        self.cell_neighbor_id = self._insert(
            "t_cell_neighbor",
            site_cell_id=self.site_cell_id,
            neighbor_pci=43,
            neighbor_earfcn=1300,
        )
        geo_data = make_png(32, 24)
        self.geo_relative = Path("geo_assets") / "P-ARCHIVE" / "base.png"
        self._write(self.geo_relative, geo_data)
        self.geo_id = self._insert(
            "t_geo_source",
            project_id=self.project_id,
            source_name="园区底图",
            source_kind="image",
            file_path=self.geo_relative.as_posix(),
        )

        # 会话 / 事件 / 轨迹（JSON 中写入旧 ID，导入时应全部重映射）
        self.session_id = TestSessionDAO(self.db).create(
            self.project_id, "归档会话", sample_time
        )
        self.event_id = self._insert(
            "t_rf_event",
            project_id=self.project_id,
            point_id=self.point_id,
            event_time=sample_time,
            event_type="weak_coverage",
            session_id=self.session_id,
        )
        self.trace_id = self._insert(
            "t_sample_trace",
            session_id=self.session_id,
            project_id=self.project_id,
            point_id=self.point_id,
            sample_time=sample_time,
            source="adb",
            rsrp=-90.0,
            neighbors_json=json.dumps([{"pci": 43, "rsrp": -105.0}]),
            events_json=json.dumps(
                [
                    {
                        "event_id": self.event_id,
                        "project_id": self.project_id,
                        "point_id": self.point_id,
                        "session_id": self.session_id,
                    }
                ]
            ),
            raw_json=json.dumps(
                {
                    "project_id": self.project_id,
                    "point_id": self.point_id,
                    "session_id": self.session_id,
                    "event": {"event_id": self.event_id},
                    "note": "保持原样",
                },
                ensure_ascii=False,
            ),
        )

        # 另一个工程：导出时必须被隔离
        self.other_project_id = self.create_project("P-OTHER", site_name="其它站点")
        self.other_point_id = self.add_point(self.other_project_id, "1F", "其它点位")
        self._insert(
            "t_lte_serving_cell",
            point_id=self.other_point_id,
            sample_time=sample_time,
            network_mode="LTE",
            pci=99,
            rsrp=-70.0,
        )



    def _export(self, name: str = "project.4gproj"):
        return self.service.export_project(self.project_id, self.root / name)

    # ------------------------------------------------------------------
    # 导出 / 预览
    # ------------------------------------------------------------------
    def test_export_creates_versioned_package_and_isolates_project(self) -> None:
        result = self._export()
        self.assertTrue(result.path.is_file())
        self.assertEqual(result.project_no, "P-ARCHIVE")
        self.assertEqual(result.file_count, 6)  # 4 张照片 + 1 个地图文件 + 1 个地理源
        self.assertEqual(result.missing_files, ())
        self.assertGreater(result.byte_size, 0)

        info = self.service.inspect_package(result.path)
        self.assertEqual(info.project_no, "P-ARCHIVE")
        self.assertEqual(info.schema_version, SCHEMA_VERSION)
        self.assertEqual(info.point_count, 12)
        self.assertEqual(info.counts["t_point_photo"], 4)
        self.assertEqual(info.counts["t_map_layer"], 2)
        self.assertEqual(info.counts["t_heatmap_scan"], 1)
        self.assertEqual(info.missing_files, ())

        with zipfile.ZipFile(result.path) as archive:
            names = set(archive.namelist())
            self.assertIn("manifest.json", names)
            self.assertIn(DATABASE_MEMBER, names)
            self.assertTrue(any(name.startswith("files/photos/") for name in names))
            self.assertTrue(any(name.startswith("files/maps/") for name in names))
            self.assertTrue(any(name.startswith("files/geo/") for name in names))
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            manifest_text = archive.read("manifest.json").decode("utf-8")
            db_bytes = archive.read(DATABASE_MEMBER)

        self.assertEqual(manifest["format"], ARCHIVE_FORMAT)
        self.assertEqual(manifest["format_version"], ARCHIVE_FORMAT_VERSION)
        self.assertEqual(manifest["schema_version"], SCHEMA_VERSION)
        self.assertEqual(manifest["counts"]["t_heatmap_scan"], 1)
        self.assertEqual(manifest["project"]["project_no"], "P-ARCHIVE")
        self.assertNotIn(str(self.root), manifest_text)
        self.assertNotIn(":\\", manifest_text)
        self.assertEqual(manifest["database"]["path"], DATABASE_MEMBER)

        with tempfile.TemporaryDirectory() as temp_text:
            extracted = Path(temp_text) / "project.db"
            extracted.write_bytes(db_bytes)
            conn = sqlite3.connect(str(extracted))
            try:
                projects = conn.execute(
                    "SELECT project_no FROM t_project ORDER BY project_id"
                ).fetchall()
                point_count = conn.execute("SELECT COUNT(*) FROM t_sample_point").fetchone()[0]
                other_serving = conn.execute(
                    "SELECT COUNT(*) FROM t_lte_serving_cell WHERE pci = 99"
                ).fetchone()[0]
            finally:
                conn.close()
        self.assertEqual(projects, [("P-ARCHIVE",)])
        self.assertEqual(point_count, 12)
        self.assertEqual(other_serving, 0)

        # 导出不修改主库：另一个工程和原工程都还在
        self.assertEqual(self.db.query_scalar("SELECT COUNT(*) FROM t_project"), 2)
        self.assertEqual(
            self.db.query_scalar(
                "SELECT COUNT(*) FROM t_sample_point WHERE project_id = ?",
                (self.other_project_id,),
            ),
            1,
        )

    # ------------------------------------------------------------------
    # 导入 / 重映射
    # ------------------------------------------------------------------
    def test_import_remaps_ids_files_status_and_trace_json(self) -> None:
        exported = self._export()
        result = self.service.import_project(exported.path)

        self.assertNotEqual(result.project_id, self.project_id)
        self.assertEqual(result.project_no, "P-ARCHIVE-导入1")
        self.assertEqual(result.source_project_no, "P-ARCHIVE")
        self.assertEqual(result.point_count, 12)
        self.assertEqual(result.file_count, 6)
        self.assertEqual(result.missing_files, ())

        new_project = self.project_service.get_project(result.project_id)
        assert new_project is not None
        self.assertEqual(new_project["status"], "paused")
        self.assertEqual(new_project["site_name"], "归档站点")

        new_point = self.db.query_one(
            "SELECT * FROM t_sample_point WHERE project_id = ? AND floor = ? AND point_name = ?",
            (result.project_id, self.point_floor, self.point_name),
        )
        assert new_point is not None
        self.assertNotEqual(int(new_point["point_id"]), self.point_id)
        self.assertEqual(new_point["test_status"], "pending")

        new_session = self.db.query_one(
            "SELECT * FROM t_test_session WHERE project_id = ?", (result.project_id,)
        )
        assert new_session is not None
        self.assertEqual(new_session["status"], "paused")
        self.assertNotEqual(int(new_session["session_id"]), self.session_id)

        new_event = self.db.query_one(
            "SELECT * FROM t_rf_event WHERE project_id = ?", (result.project_id,)
        )
        assert new_event is not None
        self.assertEqual(int(new_event["point_id"]), int(new_point["point_id"]))
        self.assertEqual(int(new_event["session_id"]), int(new_session["session_id"]))
        self.assertNotEqual(int(new_event["event_id"]), self.event_id)

        new_trace = self.db.query_one(
            "SELECT * FROM t_sample_trace WHERE project_id = ?", (result.project_id,)
        )
        assert new_trace is not None
        self.assertEqual(int(new_trace["point_id"]), int(new_point["point_id"]))
        self.assertEqual(int(new_trace["session_id"]), int(new_session["session_id"]))
        events = json.loads(new_trace["events_json"])
        self.assertEqual(events[0]["event_id"], int(new_event["event_id"]))
        self.assertEqual(events[0]["project_id"], result.project_id)
        self.assertEqual(events[0]["point_id"], int(new_point["point_id"]))
        self.assertEqual(events[0]["session_id"], int(new_session["session_id"]))
        raw = json.loads(new_trace["raw_json"])
        self.assertEqual(raw["project_id"], result.project_id)
        self.assertEqual(raw["point_id"], int(new_point["point_id"]))
        self.assertEqual(raw["session_id"], int(new_session["session_id"]))
        self.assertEqual(raw["event"]["event_id"], int(new_event["event_id"]))
        self.assertEqual(raw["note"], "保持原样")

        serving = self.db.query_one(
            "SELECT * FROM t_lte_serving_cell WHERE point_id = ?",
            (int(new_point["point_id"]),),
        )
        self.assertIsNotNone(serving)
        gnss = self.db.query_one(
            "SELECT * FROM t_gnss_sample WHERE point_id = ?",
            (int(new_point["point_id"]),),
        )
        assert gnss is not None
        self.assertIsNotNone(
            self.db.query_one(
                "SELECT * FROM t_gnss_satellite WHERE gnss_id = ?",
                (int(gnss["gnss_id"]),),
            )
        )
        self.assertIsNotNone(
            self.db.query_one(
                "SELECT * FROM t_point_marker WHERE point_id = ?",
                (int(new_point["point_id"]),),
            )
        )
        new_cell = self.db.query_one(
            "SELECT * FROM t_site_cell WHERE project_id = ?", (result.project_id,)
        )
        assert new_cell is not None
        self.assertIsNotNone(
            self.db.query_one(
                "SELECT * FROM t_cell_neighbor WHERE site_cell_id = ?",
                (int(new_cell["site_cell_id"]),),
            )
        )

        photo_rows = self.db.query_all(
            "SELECT * FROM t_point_photo WHERE point_id = ? ORDER BY seq",
            (int(new_point["point_id"]),),
        )
        self.assertEqual(len(photo_rows), 4)
        for row in photo_rows:
            self.assertTrue(str(row["file_path"]).startswith(f"photos/{result.project_no}/"))
            self.assertNotIn(str(self.root), str(row["file_path"]))
            self.assertTrue((self.root / row["file_path"]).is_file())

        file_map = self.db.query_one(
            "SELECT * FROM t_map_layer WHERE project_id = ? AND storage_kind = 'file'",
            (result.project_id,),
        )
        assert file_map is not None
        self.assertTrue(
            str(file_map["file_path"]).startswith(f"map_assets/{result.project_no}/")
        )
        self.assertTrue((self.root / file_map["file_path"]).is_file())
        blob_map = self.db.query_one(
            "SELECT * FROM t_map_layer WHERE project_id = ? AND storage_kind = 'blob'",
            (result.project_id,),
        )
        assert blob_map is not None
        self.assertTrue(
            self.maps.load_map_image(int(blob_map["map_id"])).data.startswith(b"\x89PNG")
        )
        anchor = self.db.query_one(
            "SELECT * FROM t_map_anchor WHERE map_id = ?",
            (int(blob_map["map_id"]),),
        )
        assert anchor is not None
        self.assertEqual(anchor["anchor_name"], "A")

        scan = self.db.query_one(
            "SELECT * FROM t_heatmap_scan WHERE project_id = ? AND map_id = ?",
            (result.project_id, int(blob_map["map_id"])),
        )
        assert scan is not None
        self.assertEqual(int(scan["map_id"]), int(blob_map["map_id"]))
        self.assertAlmostEqual(float(scan["latitude"]), 30.123456)

        geo = self.db.query_one(
            "SELECT * FROM t_geo_source WHERE project_id = ?", (result.project_id,)
        )
        assert geo is not None
        self.assertTrue(
            str(geo["file_path"]).startswith(f"geo_assets/{result.project_no}/")
        )
        self.assertTrue((self.root / geo["file_path"]).is_file())

        # 原工程和原文件保持原样
        original = self.project_service.get_project(self.project_id)
        assert original is not None
        self.assertEqual(original["status"], "testing")
        self.assertEqual(self.point_status(self.point_id), "testing")
        self.assertTrue((self.root / self.photo_files[0]).is_file())

    # ------------------------------------------------------------------
    # 工程编号 / 缺失附件
    # ------------------------------------------------------------------
    def test_import_custom_project_no_and_rejects_duplicate(self) -> None:
        exported = self._export()
        first = self.service.import_project(exported.path, project_no="CUSTOM-1")
        self.assertEqual(first.project_no, "CUSTOM-1")
        count_before = self.db.query_scalar("SELECT COUNT(*) FROM t_project")
        with self.assertRaises(ProjectArchiveError):
            self.service.import_project(exported.path, project_no="CUSTOM-1")
        self.assertEqual(
            self.db.query_scalar("SELECT COUNT(*) FROM t_project"), count_before
        )

        # 默认导入自动避开已有编号
        second = self.service.import_project(exported.path)
        self.assertEqual(second.project_no, "P-ARCHIVE-导入1")
        third = self.service.import_project(exported.path)
        self.assertEqual(third.project_no, "P-ARCHIVE-导入2")

    def test_missing_attachment_is_warning_only(self) -> None:
        missing_photo = self.root / self.photo_files[0]
        missing_map = self.root / self.map_relative
        missing_photo.unlink()
        missing_map.unlink()

        exported = self._export("missing.4gproj")
        self.assertEqual(len(exported.missing_files), 2)
        self.assertEqual(exported.file_count, 4)
        info = self.service.inspect_package(exported.path)
        self.assertEqual(len(info.missing_files), 2)

        result = self.service.import_project(exported.path)
        self.assertEqual(len(result.missing_files), 2)
        self.assertEqual(result.file_count, 4)
        self.assertTrue(result.warnings)
        self.assertIn("缺失附件 2 个", result.summary())

        new_point = self.db.query_one(
            "SELECT * FROM t_sample_point WHERE project_id = ? AND floor = ? AND point_name = ?",
            (result.project_id, self.point_floor, self.point_name),
        )
        assert new_point is not None
        photo = self.db.query_one(
            "SELECT * FROM t_point_photo WHERE point_id = ? AND file_name = ?",
            (int(new_point["point_id"]), self.photo_files[0].name),
        )
        assert photo is not None
        self.assertTrue(str(photo["file_path"]).startswith(f"photos/{result.project_no}/"))
        self.assertFalse((self.root / photo["file_path"]).exists())

        file_map = self.db.query_one(
            "SELECT * FROM t_map_layer WHERE project_id = ? AND storage_kind = 'file'",
            (result.project_id,),
        )
        assert file_map is not None
        self.assertTrue(
            str(file_map["file_path"]).startswith(f"map_assets/{result.project_no}/")
        )
        self.assertFalse((self.root / file_map["file_path"]).exists())

    # ------------------------------------------------------------------
    # 安全 / 回滚
    # ------------------------------------------------------------------
    def test_rejects_invalid_zip_and_zip_slip(self) -> None:
        fake = self.root / "fake.4gproj"
        fake.write_text("not a zip", encoding="utf-8")
        with self.assertRaises(ProjectArchiveError):
            self.service.inspect_package(fake)

        evil = self.root / "evil.4gproj"
        with zipfile.ZipFile(evil, "w") as archive:
            archive.writestr("../evil.txt", b"escape")
        with self.assertRaises(ProjectArchiveError) as ctx:
            self.service.inspect_package(evil)
        self.assertIn("非法路径", str(ctx.exception))
        self.assertFalse((self.root.parent / "evil.txt").exists())

    def _rewrite_zip(
        self, source: Path, target: Path, updates: dict[str, bytes]
    ) -> Path:
        with zipfile.ZipFile(source) as reader, zipfile.ZipFile(
            target, "w", compression=zipfile.ZIP_DEFLATED
        ) as writer:
            for info in reader.infolist():
                data = updates.get(info.filename, reader.read(info.filename))
                writer.writestr(info, data)
        return target

    def test_import_v6_package_loads_heatmap_scan_as_empty(self) -> None:
        """v6 旧包没有 t_heatmap_scan：导入仍成功，新表按 0 行处理。"""
        exported = self._export("v7.4gproj")
        with zipfile.ZipFile(exported.path) as archive:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            db_bytes = archive.read(DATABASE_MEMBER)
        with tempfile.TemporaryDirectory() as temp_text:
            legacy_db = Path(temp_text) / "legacy.db"
            legacy_db.write_bytes(db_bytes)
            conn = sqlite3.connect(str(legacy_db))
            try:
                conn.execute("DROP TABLE t_heatmap_scan")
                conn.execute("PRAGMA user_version = 6")
                conn.commit()
            finally:
                conn.close()
            legacy_bytes = legacy_db.read_bytes()
        manifest["schema_version"] = 6
        manifest["counts"].pop("t_heatmap_scan", None)
        manifest["database"]["byte_size"] = len(legacy_bytes)
        manifest["database"]["sha256"] = hashlib.sha256(legacy_bytes).hexdigest()
        legacy = self._rewrite_zip(
            exported.path,
            self.root / "v6.4gproj",
            {
                DATABASE_MEMBER: legacy_bytes,
                "manifest.json": json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
            },
        )

        info = self.service.inspect_package(legacy)
        self.assertEqual(info.schema_version, 6)
        self.assertEqual(info.counts["t_heatmap_scan"], 0)
        result = self.service.import_project(legacy)
        self.assertEqual(
            int(
                self.db.query_scalar(
                    "SELECT COUNT(*) FROM t_heatmap_scan WHERE project_id = ?",
                    (result.project_id,),
                )
            ),
            0,
        )
        self.assertEqual(result.counts["t_heatmap_scan"], 0)
        self.assertEqual(result.point_count, 12)

    def test_rejects_tampered_database_and_file_hashes(self) -> None:
        exported = self._export("good.4gproj")
        with zipfile.ZipFile(exported.path) as archive:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            names = archive.namelist()
        manifest["database"]["sha256"] = "0" * 64
        tampered_db = self._rewrite_zip(
            exported.path,
            self.root / "bad-db.4gproj",
            {"manifest.json": json.dumps(manifest, ensure_ascii=False).encode("utf-8")},
        )
        with self.assertRaises(ProjectArchiveError) as ctx:
            self.service.inspect_package(tampered_db)
        self.assertIn("数据库 SHA-256", str(ctx.exception))

        attachment = next(
            name for name in names if name.startswith("files/photos/")
        )
        with zipfile.ZipFile(exported.path) as archive:
            original = archive.read(attachment)
        tampered_file = self._rewrite_zip(
            exported.path,
            self.root / "bad-file.4gproj",
            {attachment: b"X" * len(original)},
        )
        with self.assertRaises(ProjectArchiveError) as ctx:
            self.service.inspect_package(tampered_file)
        self.assertIn("SHA-256", str(ctx.exception))

        manifest["schema_version"] = 4
        wrong_version = self._rewrite_zip(
            exported.path,
            self.root / "bad-version.4gproj",
            {"manifest.json": json.dumps(manifest, ensure_ascii=False).encode("utf-8")},
        )
        with self.assertRaises(ProjectArchiveError) as ctx:
            self.service.inspect_package(wrong_version)
        self.assertIn("schema 版本", str(ctx.exception))

    def test_failed_import_rolls_back_database_and_files(self) -> None:
        exported = self._export()
        project_count = self.db.query_scalar("SELECT COUNT(*) FROM t_project")
        self.db.execute(
            "CREATE TRIGGER fail_photo BEFORE INSERT ON t_point_photo "
            "BEGIN SELECT RAISE(ABORT, 'test failure'); END"
        )
        new_no = "P-ARCHIVE-导入1"
        with self.assertRaises(ProjectArchiveError):
            self.service.import_project(exported.path)

        self.assertEqual(
            self.db.query_scalar("SELECT COUNT(*) FROM t_project"), project_count
        )
        self.assertIsNone(
            self.db.query_one(
                "SELECT project_id FROM t_project WHERE project_no = ?", (new_no,)
            )
        )
        photo_root = self.root / "photos" / new_no
        map_root = self.root / "map_assets" / new_no
        self.assertFalse(
            photo_root.exists() and any(path.is_file() for path in photo_root.rglob("*"))
        )
        self.assertFalse(
            map_root.exists() and any(path.is_file() for path in map_root.rglob("*"))
        )
        # 原工程和原附件仍在
        self.assertTrue((self.root / self.photo_files[0]).is_file())
        self.assertTrue((self.root / self.map_relative).is_file())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
