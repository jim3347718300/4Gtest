"""工程 + 采样点业务测试：建工程、批量导入、状态机、进度与续测。"""

from __future__ import annotations

import unittest

from db.dao.sample_point_dao import SamplePointDAO
from db.exceptions import DuplicateRecordError, RecordNotFoundError
from db.models import SamplePoint
from tests.db_base import DatabaseTestCase


class ProjectTest(DatabaseTestCase):
    def test_create_project_defaults(self):
        project_id = self.project_service.create_project(
            {"project_no": "P-100", "site_name": "某大厦", "operator": "cmcc"}
        )
        row = self.project_service.get_project(project_id)
        self.assertEqual(row["status"], "draft")
        self.assertEqual(row["operator"], "cmcc")
        self.assertEqual(row["test_spec"], "室内分布工程勘测表2")
        self.assertTrue(row["survey_time"])
        self.assertTrue(row["create_time"])
        self.assertTrue(row["update_time"])

    def test_create_project_validation(self):
        with self.assertRaises(ValueError):
            self.project_service.create_project({"project_no": "", "site_name": "A"})
        with self.assertRaises(ValueError):
            self.project_service.create_project({"project_no": "P", "site_name": "   "})
        with self.assertRaises(ValueError):
            self.project_service.create_project(
                {"project_no": "P2", "site_name": "A", "operator": "unknown"}
            )

    def test_duplicate_project_no(self):
        self.create_project("P-001")
        with self.assertRaises(DuplicateRecordError):
            self.create_project("P-001")

    def test_update_project_fields(self):
        project_id = self.create_project("P-001")
        self.project_service.update_project(project_id, site_name="新站点", tester="张三")
        row = self.project_service.get_project(project_id)
        self.assertEqual(row["site_name"], "新站点")
        self.assertEqual(row["tester"], "张三")
        with self.assertRaises(ValueError):
            self.project_service.update_project(project_id, status="completed")

    def test_state_machine(self):
        project_id = self.create_project("P-001")
        with self.assertRaises(ValueError):
            self.project_service.transition_status(project_id, "completed")
        self.project_service.start_testing(project_id)
        self.assertEqual(self.project_service.get_project(project_id)["status"], "testing")
        self.project_service.pause_testing(project_id)
        self.assertEqual(self.project_service.get_project(project_id)["status"], "paused")
        self.project_service.start_testing(project_id)
        self.project_service.complete_project(project_id)
        self.assertEqual(self.project_service.get_project(project_id)["status"], "completed")
        self.project_service.archive_project(project_id)
        with self.assertRaises(ValueError):
            self.project_service.start_testing(project_id)
        self.assertEqual(self.project_service.transition_status(project_id, "archived"), 0)

    def test_list_projects(self):
        project_id = self.create_project("P-002", site_name="甲大厦")
        self.create_project("P-001", site_name="乙大厦")
        rows = self.project_service.list_projects(keyword="甲")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["project_id"], project_id)
        self.assertEqual(rows[0]["point_total"], 0)
        self.assertEqual(len(self.project_service.list_projects(status="draft")), 2)
        with self.assertRaises(ValueError):
            self.project_service.list_projects(status="oops")

    def test_delete_project(self):
        project_id = self.create_project("P-001")
        self.add_point(project_id, "1F", "大堂")
        self.assertEqual(self.project_service.delete_project(project_id), 1)
        with self.assertRaises(RecordNotFoundError):
            self.project_service.delete_project(project_id)
        self.assertEqual(SamplePointDAO(self.db).count(), 0)


class PointTest(DatabaseTestCase):
    def test_add_points_and_progress(self):
        project_id = self.create_project()
        inserted = self.project_service.add_points(
            project_id,
            [
                SamplePoint(floor="1F", point_name="大堂"),
                {"floor": "1F", "point_name": "电梯口", "point_type": "elevator"},
                {"floor": "B1", "point_name": "车库", "point_type": "garage"},
            ],
        )
        self.assertEqual(inserted, 3)
        progress = self.project_service.progress(project_id)
        self.assertEqual(progress["total"], 3)
        self.assertEqual(progress["pending"], 3)
        self.assertEqual(progress["percent"], 0.0)
        self.assertEqual(SamplePointDAO(self.db).floor_list(project_id), ["1F", "B1"])
        row = SamplePointDAO(self.db).get_by_name(project_id, "B1", "车库")
        self.assertEqual(row["point_type"], "garage")
        self.assertEqual(row["test_status"], "pending")

    def test_batch_import_rolls_back_on_duplicate(self):
        project_id = self.create_project()
        with self.assertRaises(DuplicateRecordError):
            self.project_service.add_points(
                project_id,
                [
                    {"floor": "1F", "point_name": "大堂"},
                    {"floor": "1F", "point_name": "大堂"},
                ],
            )
        self.assertEqual(SamplePointDAO(self.db).count_by_project(project_id), 0)

    def test_add_point_requires_name(self):
        project_id = self.create_project()
        with self.assertRaises(ValueError):
            self.project_service.add_points(project_id, [{"floor": "1F", "point_name": "  "}])

    def test_add_points_rejected_after_completed(self):
        project_id = self.create_project()
        self.add_point(project_id, "1F", "大堂")
        self.project_service.start_testing(project_id)
        self.project_service.complete_project(project_id)
        with self.assertRaises(ValueError):
            self.add_point(project_id, "2F", "楼道")

    def test_set_status_and_resume(self):
        project_id = self.create_project()
        ids = [self.add_point(project_id, "1F", f"点位{x}") for x in ("A", "B", "C")]
        self.project_service.set_point_status(ids[0], "done")
        nxt = self.project_service.resume_point(project_id)
        self.assertEqual(nxt["point_id"], ids[1])
        self.project_service.set_point_status(ids[1], "failed")
        nxt = self.project_service.resume_point(project_id)
        self.assertEqual(nxt["point_id"], ids[1])
        with self.assertRaises(ValueError):
            self.project_service.set_point_status(ids[1], "bogus")
        with self.assertRaises(RecordNotFoundError):
            self.project_service.set_point_status(9999, "done")

    def test_list_points_filters(self):
        project_id = self.create_project()
        self.add_point(project_id, "1F", "A")
        self.add_point(project_id, "2F", "B")
        self.assertEqual(len(self.project_service.list_points(project_id, floor="1F")), 1)
        self.assertEqual(len(self.project_service.list_points(project_id, status="pending")), 2)

    def test_resume_resets_stale_testing(self):
        project_id = self.create_project()
        point_id = self.add_point(project_id, "1F", "A")
        self.project_service.set_point_status(point_id, "testing")
        nxt = self.project_service.resume_point(project_id)
        self.assertEqual(nxt["point_id"], point_id)
        self.assertEqual(self.point_status(point_id), "pending")


if __name__ == "__main__":
    unittest.main()

