"""数据库维护单测：信息统计、备份、还原、历史数据清理、整理。"""

from __future__ import annotations

import sqlite3
import unittest

from db.exceptions import DatabaseError
from services.maintenance_service import MaintenanceService
from tests.db_base import DatabaseTestCase


class MaintenanceServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = MaintenanceService(
            self.db, backup_dir=self.db_path.parent / "backups"
        )
        self.pid = self.create_project("P-001")
        self.add_points(
            self.pid,
            [
                {"floor": "1F", "point_name": "窗口", "point_type": "indoor"},
                {"floor": "1F", "point_name": "走廊中点", "point_type": "corridor"},
            ],
        )

    # ------------------------------------------------------------------
    # 信息
    # ------------------------------------------------------------------
    def test_info_reports_counts_and_size(self) -> None:
        info = self.service.info()
        self.assertEqual(info.project_total, 1)
        self.assertEqual(info.project_by_status.get("draft"), 1)
        self.assertEqual(info.point_total, 2)
        self.assertTrue(info.exists)
        self.assertGreater(info.size_bytes, 0)
        self.assertEqual(info.path, self.db_path)
        self.assertIn("工程 1 个", info.summary())

    # ------------------------------------------------------------------
    # 备份 / 还原
    # ------------------------------------------------------------------
    def test_backup_creates_readable_copy(self) -> None:
        target = self.service.backup()
        self.assertTrue(target.is_file())
        self.assertTrue(target.name.startswith("survey_data-"))
        self.assertEqual(target.parent, self.db_path.parent / "backups")
        conn = sqlite3.connect(str(target))
        try:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            count = conn.execute("SELECT COUNT(*) FROM t_project").fetchone()[0]
        finally:
            conn.close()
        self.assertIn("t_project", tables)
        self.assertEqual(count, 1)

    def test_backup_to_directory_uses_timestamp_name(self) -> None:
        target = self.service.backup(self.db_path.parent)
        self.assertTrue(target.is_file())
        self.assertTrue(target.name.endswith(".db"))

    def test_restore_reverts_to_backup(self) -> None:
        backup_path = self.service.backup()
        self.project_service.create_project(
            {"project_no": "P-002", "site_name": "二号站"}
        )
        self.assertEqual(len(self.project_service.list_projects()), 2)
        safety = self.service.restore(backup_path)
        self.assertIsNotNone(safety)
        self.assertTrue(safety.is_file())
        self.assertEqual(len(self.project_service.list_projects()), 1)
        self.assertEqual(
            self.project_service.list_projects()[0]["project_no"], "P-001"
        )
        self.assertEqual(self.service.info().point_total, 2)

    def test_restore_rejects_foreign_database(self) -> None:
        foreign = self.db_path.parent / "foreign.db"
        conn = sqlite3.connect(str(foreign))
        try:
            conn.execute("CREATE TABLE something (id INTEGER PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(DatabaseError):
            self.service.restore(foreign)
        # 原库未被破坏，仍可读写
        self.assertEqual(len(self.project_service.list_projects()), 1)

    def test_restore_missing_file_rejected(self) -> None:
        with self.assertRaises(DatabaseError):
            self.service.restore(self.db_path.parent / "not-exists.db")

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------
    def test_cleanup_archived_with_cascade(self) -> None:
        self.project_service.archive_project(self.pid)
        plan = self.service.plan_cleanup(statuses=("archived",))
        self.assertTrue(plan.dry_run)
        self.assertEqual(plan.projects, 1)
        self.assertEqual(plan.points, 2)
        self.assertIn("将删除", plan.summary())
        self.assertEqual(len(self.project_service.list_projects()), 1)  # dry-run 不删除
        result = self.service.cleanup(statuses=("archived",))
        self.assertFalse(result.dry_run)
        self.assertEqual(result.projects, 1)
        self.assertEqual(self.project_service.list_projects(), [])
        self.assertEqual(self.service.info().point_total, 0)

    def test_cleanup_honours_retention_days(self) -> None:
        self.project_service.archive_project(self.pid)
        self.assertEqual(
            self.service.plan_cleanup(statuses=("archived",), older_than_days=30).projects,
            0,
        )
        self.db.execute(
            "UPDATE t_project SET update_time = ? WHERE project_id = ?",
            ("2020-01-01 00:00:00", self.pid),
        )
        self.assertEqual(
            self.service.plan_cleanup(statuses=("archived",), older_than_days=30).projects,
            1,
        )

    def test_cleanup_rejects_testing_and_empty_status(self) -> None:
        self.project_service.start_testing(self.pid)
        with self.assertRaises(ValueError):
            self.service.plan_cleanup(statuses=("testing",))
        with self.assertRaises(ValueError):
            self.service.plan_cleanup(statuses=())
        with self.assertRaises(ValueError):
            self.service.plan_cleanup(statuses=("unknown",))

    def test_vacuum_keeps_data(self) -> None:
        self.service.vacuum()
        self.assertEqual(len(self.project_service.list_projects()), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
