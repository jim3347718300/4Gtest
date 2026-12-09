"""采样点批量初始化单测：落库、幂等、工程状态约束、点位增删改。"""

from __future__ import annotations

import unittest

from db.exceptions import DuplicateRecordError
from services.point_template_service import PointTemplate, PointTemplateService, TemplateSet
from tests.db_base import DatabaseTestCase


class PointTemplateInitializeTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = PointTemplateService(self.db)
        self.pid = self.create_project("P-100")

    def test_preview_then_initialize(self) -> None:
        self.assertEqual(self.service.preview(self.pid, ["B1", "1F"]), (24, 0))
        result = self.service.initialize(self.pid, ["B1", "1F"], TemplateSet())
        self.assertEqual(result.inserted, 24)
        self.assertEqual(result.skipped, 0)
        self.assertEqual(result.total, 24)
        self.assertIn("新增 24 条", result.summary())
        progress = self.project_service.progress(self.pid)
        self.assertEqual(progress["total"], 24)
        self.assertEqual(progress["pending"], 24)
        stats = self.service.floor_stats(self.pid)
        self.assertEqual([item["floor"] for item in stats], ["1F", "B1"])
        points = self.service.list_points(self.pid)
        self.assertTrue(all(row["test_status"] == "pending" for row in points))
        self.assertEqual({row["floor"] for row in points}, {"B1", "1F"})

    def test_initialize_is_idempotent(self) -> None:
        self.service.initialize(self.pid, ["1F"], TemplateSet())
        second = self.service.initialize(self.pid, ["1F"], TemplateSet())
        self.assertEqual(second.inserted, 0)
        self.assertEqual(second.skipped, 12)
        self.assertEqual(self.project_service.progress(self.pid)["total"], 12)

    def test_custom_templates_and_floor_normalization(self) -> None:
        templates = TemplateSet([PointTemplate("A", "indoor"), PointTemplate("B", "corridor")])
        result = self.service.initialize(self.pid, ["b1"], templates)
        self.assertEqual(result.inserted, 2)
        rows = self.service.list_points(self.pid)
        self.assertEqual([row["floor"] for row in rows], ["B1", "B1"])
        self.assertEqual({row["point_type"] for row in rows}, {"indoor", "corridor"})

    def test_completed_or_archived_project_rejected(self) -> None:
        self.project_service.start_testing(self.pid)
        self.project_service.complete_project(self.pid)
        with self.assertRaises(ValueError):
            self.service.initialize(self.pid, ["1F"])
        archived = self.create_project("P-200")
        self.project_service.archive_project(archived)
        with self.assertRaises(ValueError):
            self.service.initialize(archived, ["1F"])

    def test_add_rename_delete_point(self) -> None:
        point_id = self.service.add_point(self.pid, "1F", "会议室", "public", "东侧")
        rows = self.service.list_points(self.pid, "1F")
        self.assertEqual(rows[0]["point_name"], "会议室")
        self.assertEqual(self.service.rename_point(point_id, "会议室A"), 1)
        with self.assertRaises(DuplicateRecordError):
            self.service.add_point(self.pid, "1F", "会议室A")
        second = self.service.add_point(self.pid, "1F", "前台")
        with self.assertRaises(DuplicateRecordError):
            self.service.rename_point(second, "会议室A")
        self.assertEqual(self.service.delete_point(point_id), 1)
        remaining = self.service.list_points(self.pid)
        self.assertEqual([row["point_name"] for row in remaining], ["前台"])
        self.service.delete_point(second)
        self.assertEqual(self.service.list_points(self.pid), [])

    def test_add_point_validates_floor_and_name(self) -> None:
        with self.assertRaises(ValueError):
            self.service.add_point(self.pid, "1F", "  ")
        with self.assertRaises(ValueError):
            self.service.add_point(self.pid, "设备层", "会议室")

    def test_initialize_requires_floors(self) -> None:
        with self.assertRaises(ValueError):
            self.service.initialize(self.pid, [])

    def test_unknown_project_rejected(self) -> None:
        with self.assertRaises(Exception):
            self.service.initialize(99999, ["1F"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
