"""database.py + schema.sql 的结构、约束、事务与备份测试。"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path

from db.dao.neighbor_cell_dao import NeighborCellDAO
from db.dao.performance_dao import PerformanceDAO
from db.dao.project_dao import ProjectDAO
from db.dao.sample_point_dao import SamplePointDAO
from db.dao.serving_cell_dao import ServingCellDAO
from db.dao.voice_call_dao import VoiceCallDAO
from db.database import SCHEMA_VERSION, default_db_path
from db.exceptions import DatabaseError, DuplicateRecordError, ForeignKeyViolationError
from db.models import now_text
from tests.db_base import DatabaseTestCase

CORE_TABLES = {
    "t_project",
    "t_sample_point",
    "t_lte_serving_cell",
    "t_lte_neighbor_cell",
    "t_performance_test",
    "t_voice_call_test",
    "t_rf_event",
    # schema v2：地图布点
    "t_map_layer",
    "t_point_marker",
    "t_map_anchor",
    # schema v3：GNSS 定位与卫星
    "t_gnss_sample",
    "t_gnss_satellite",
    # schema v4：点位四周照片
    "t_point_photo",
    # schema v5：测试会话 / 轨迹 / 工参 / 邻区 / 地理源
    "t_test_session",
    "t_sample_trace",
    "t_site_cell",
    "t_cell_neighbor",
    "t_geo_source",
    # schema v7：室内 GPS 扫图采样（只服务热力图）
    "t_heatmap_scan",
}
CORE_VIEWS = {
    "v_point_serving_summary",
    "v_point_full",
    "v_project_summary",
    "v_map_marker_detail",
    "v_point_gnss",
    "v_point_photo",
    "v_trace_session_summary",
    "v_site_cell_detail",
}


class SchemaTest(DatabaseTestCase):
    def test_core_tables_and_views(self):
        self.assertEqual(set(self.db.table_names()), CORE_TABLES)
        self.assertEqual(set(self.db.view_names()), CORE_VIEWS)

    def test_schema_version(self):
        self.assertEqual(self.db.schema_version, SCHEMA_VERSION)

    def test_init_idempotent(self):
        self.db.init()
        self.db.init()
        self.assertEqual(set(self.db.table_names()), CORE_TABLES)
        self.assertEqual(self.db.schema_version, SCHEMA_VERSION)

    def test_pragmas_applied(self):
        self.assertEqual(int(self.db.query_scalar("PRAGMA foreign_keys")), 1)
        self.assertEqual(str(self.db.query_scalar("PRAGMA journal_mode")).lower(), "wal")
        self.assertEqual(int(self.db.query_scalar("PRAGMA busy_timeout")), 5000)

    def test_default_db_path(self):
        self.assertEqual(default_db_path().name, "survey_data.db")

    def test_integrity_and_foreign_key_check(self):
        integrity, fk_rows = self.db.integrity_check()
        self.assertEqual(integrity, "ok")
        self.assertEqual(fk_rows, [])

    def test_index_and_trigger_exist(self):
        indexes = {
            row["name"]
            for row in self.db.query_all(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%'"
            )
        }
        self.assertIn("idx_point_project_status", indexes)
        self.assertIn("idx_serving_point_time", indexes)
        self.assertIn("idx_voice_point_index", indexes)
        self.assertIn("idx_session_project", indexes)
        self.assertIn("idx_trace_session", indexes)
        self.assertIn("idx_site_cell_pci", indexes)
        self.assertIn("idx_cell_neighbor_cell", indexes)
        self.assertIn("idx_event_session", indexes)
        self.assertIn("idx_heatmap_scan_map_time", indexes)
        self.assertIn("idx_heatmap_scan_project_time", indexes)
        trigger = self.db.query_scalar(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' "
            "AND name = 'trg_project_touch_update_time'"
        )
        self.assertEqual(int(trigger), 1)


class ConstraintTest(DatabaseTestCase):
    def test_unique_project_no(self):
        dao = ProjectDAO(self.db)
        dao.insert({"project_no": "P-001", "survey_time": now_text(), "site_name": "A"})
        with self.assertRaises(DuplicateRecordError):
            dao.insert({"project_no": "P-001", "survey_time": now_text(), "site_name": "B"})

    def test_unique_point_per_project_floor_name(self):
        project_id = self.create_project()
        self.add_point(project_id, "1F", "大堂")
        with self.assertRaises(DuplicateRecordError):
            self.add_point(project_id, "1F", "大堂")
        self.add_point(project_id, "1F", "电梯口")
        self.assertEqual(SamplePointDAO(self.db).count_by_project(project_id), 2)

    def test_status_check_constraint(self):
        with self.assertRaises(DatabaseError):
            ProjectDAO(self.db).insert(
                {"project_no": "P-X", "survey_time": now_text(), "site_name": "A", "status": "bogus"}
            )

    def test_foreign_key_enforced(self):
        with self.assertRaises(ForeignKeyViolationError):
            SamplePointDAO(self.db).insert({"project_id": 9999, "point_name": "孤儿点位"})

    def test_pci_range_check(self):
        project_id = self.create_project()
        point_id = self.add_point(project_id, "1F", "大堂")
        with self.assertRaises(DatabaseError):
            ServingCellDAO(self.db).insert(
                {"point_id": point_id, "sample_time": now_text(), "pci": 600}
            )

    def test_cascade_delete_project(self):
        project_id = self.create_project()
        point_id = self.add_point(project_id, "1F", "大堂")
        serving = ServingCellDAO(self.db)
        neighbor = NeighborCellDAO(self.db)
        perf = PerformanceDAO(self.db)
        voice = VoiceCallDAO(self.db)
        serving.insert({"point_id": point_id, "sample_time": now_text(), "pci": 10, "rsrp": -85})
        neighbor.insert({"point_id": point_id, "sample_time": now_text(), "pci": 11})
        perf.insert({"point_id": point_id, "test_time": now_text(), "download_speed": 30.0})
        voice.insert({"point_id": point_id, "call_index": 1, "test_time": now_text()})

        self.assertEqual(ProjectDAO(self.db).delete(project_id), 1)
        self.assertEqual(SamplePointDAO(self.db).count(), 0)
        self.assertEqual(serving.count(), 0)
        self.assertEqual(neighbor.count(), 0)
        self.assertEqual(perf.count(), 0)
        self.assertEqual(voice.count(), 0)


class TriggerAndBackupTest(DatabaseTestCase):
    def test_update_time_trigger(self):
        project_id = self.create_project()
        dao = ProjectDAO(self.db)
        self.db.execute(
            "UPDATE t_project SET update_time = '2000-01-01 00:00:00' WHERE project_id = ?",
            (project_id,),
        )
        self.assertEqual(dao.get(project_id)["update_time"], "2000-01-01 00:00:00")
        self.db.execute("UPDATE t_project SET site_name = '新站点' WHERE project_id = ?", (project_id,))
        self.assertNotEqual(dao.get(project_id)["update_time"], "2000-01-01 00:00:00")

    def test_backup_copies_data(self):
        project_id = self.create_project()
        self.add_point(project_id, "1F", "大堂")
        target = Path(self._tmp_dir.name) / "backup" / "survey_backup.db"
        self.db.backup(target)
        self.assertTrue(target.exists())

        conn = sqlite3.connect(str(target))
        try:
            tables = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            project_cnt = conn.execute("SELECT COUNT(*) FROM t_project").fetchone()[0]
            point_cnt = conn.execute("SELECT COUNT(*) FROM t_sample_point").fetchone()[0]
        finally:
            conn.close()
        self.assertIn("t_project", tables)
        self.assertEqual(project_cnt, 1)
        self.assertEqual(point_cnt, 1)

    def test_transaction_rollback(self):
        dao = ProjectDAO(self.db)
        with self.assertRaises(RuntimeError):
            with self.db.transaction():
                dao.insert({"project_no": "P-ROLLBACK", "survey_time": now_text(), "site_name": "A"})
                raise RuntimeError("模拟采集中断")
        self.assertEqual(dao.count("project_no = ?", ("P-ROLLBACK",)), 0)

    def test_nested_transaction_uses_savepoint(self):
        dao = ProjectDAO(self.db)
        with self.db.transaction():
            dao.insert({"project_no": "P-OUTER", "survey_time": now_text(), "site_name": "A"})
            with self.assertRaises(RuntimeError):
                with self.db.transaction():
                    dao.insert({"project_no": "P-INNER", "survey_time": now_text(), "site_name": "B"})
                    raise RuntimeError("内层失败")
        self.assertEqual(dao.count("project_no = ?", ("P-OUTER",)), 1)
        self.assertEqual(dao.count("project_no = ?", ("P-INNER",)), 0)


if __name__ == "__main__":
    unittest.main()

