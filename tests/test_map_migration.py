"""schema v2 迁移测试：老库自动升级、升级前备份、新库/升级库结构一致。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from db.database import SCHEMA_VERSION, DatabaseManager
from db.exceptions import SchemaVersionError

_V1_DDL = """
CREATE TABLE t_project (
    project_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    project_no  TEXT NOT NULL UNIQUE,
    survey_time TEXT NOT NULL,
    site_name   TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'draft'
);

CREATE TABLE t_sample_point (
    point_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    floor      TEXT NOT NULL DEFAULT '',
    point_name TEXT NOT NULL
);

PRAGMA user_version = 1;
"""

_NEW_TABLES = ("t_map_layer", "t_point_marker", "t_map_anchor")
_V3_TABLES = ("t_gnss_sample", "t_gnss_satellite")


def _create_v1_db(path: Path) -> None:
    """造一个 v1 老库（含一条工程 + 一条点位，模拟现场已有数据）。"""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_V1_DDL)
        conn.execute(
            "INSERT INTO t_project (project_no, survey_time, site_name) "
            "VALUES ('P-OLD', '2024-05-01 09:00:00', '老站点')"
        )
        conn.execute(
            "INSERT INTO t_sample_point (project_id, floor, point_name) "
            "VALUES (1, '1F', '窗口')"
        )
        conn.commit()
    finally:
        conn.close()


class MapMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "survey_data.db"

    # ------------------------------------------------------------------
    @staticmethod
    def _columns(db: DatabaseManager, table: str) -> list[tuple]:
        rows = db.query_all(f"PRAGMA table_info({table})")
        return [tuple(row) for row in rows]

    @staticmethod
    def _indexes(db: DatabaseManager, table: str) -> list[str]:
        rows = db.query_all(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = ? AND name NOT LIKE 'sqlite_%' ORDER BY name",
            (table,),
        )
        return [str(row["name"]) for row in rows]

    @staticmethod
    def _views(db: DatabaseManager) -> dict[str, str]:
        rows = db.query_all("SELECT name, sql FROM sqlite_master WHERE type = 'view'")
        return {str(row["name"]): " ".join(str(row["sql"] or "").split()) for row in rows}

    # ------------------------------------------------------------------
    def test_upgrade_v1_to_latest_keeps_data_and_backs_up(self) -> None:
        _create_v1_db(self.path)
        db = DatabaseManager(self.path).init()
        self.addCleanup(db.close_all)

        self.assertEqual(SCHEMA_VERSION, 3)
        self.assertEqual(db.schema_version, 3)
        self.assertTrue(set(_NEW_TABLES) <= set(db.table_names()))
        self.assertTrue(set(_V3_TABLES) <= set(db.table_names()))
        self.assertIn("v_map_marker_detail", db.view_names())
        self.assertIn("v_point_gnss", db.view_names())
        self.assertEqual(db.query_scalar("SELECT site_name FROM t_project"), "老站点")
        self.assertEqual(db.query_scalar("SELECT COUNT(*) FROM t_sample_point"), 1)

        backups = sorted(self.dir.glob("survey_data.db.before-v3-*"))
        self.assertEqual(len(backups), 1, f"升级前应保留一份备份：{backups}")
        conn = sqlite3.connect(str(backups[0]))
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM t_sample_point").fetchone()[0], 1
            )
        finally:
            conn.close()

    def test_init_twice_does_not_create_extra_backup(self) -> None:
        _create_v1_db(self.path)
        db = DatabaseManager(self.path).init()
        self.addCleanup(db.close_all)
        db.init()
        self.assertEqual(len(list(self.dir.glob("survey_data.db.before-v3-*"))), 1)

    def test_fresh_and_upgraded_schema_are_identical(self) -> None:
        _create_v1_db(self.path)
        upgraded = DatabaseManager(self.path).init()
        self.addCleanup(upgraded.close_all)
        fresh = DatabaseManager(self.dir / "fresh.db").init()
        self.addCleanup(fresh.close_all)

        for table in _NEW_TABLES + _V3_TABLES:
            self.assertEqual(
                self._columns(fresh, table), self._columns(upgraded, table), table
            )
            self.assertEqual(self._indexes(fresh, table), self._indexes(upgraded, table))
        fresh_views = self._views(fresh)
        upgraded_views = self._views(upgraded)
        self.assertIn("v_map_marker_detail", fresh_views)
        self.assertIn("v_map_marker_detail", upgraded_views)
        self.assertEqual(
            fresh_views["v_map_marker_detail"], upgraded_views["v_map_marker_detail"]
        )
        self.assertIn("v_point_gnss", fresh_views)
        self.assertEqual(fresh_views["v_point_gnss"], upgraded_views.get("v_point_gnss"))

    def test_newer_schema_version_is_rejected(self) -> None:
        fresh = DatabaseManager(self.path).init()
        self.addCleanup(fresh.close_all)
        fresh.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        fresh.close_all()

        newer = DatabaseManager(self.path)
        self.addCleanup(newer.close_all)
        with self.assertRaises(SchemaVersionError):
            newer.init()

    def test_migration_statements_cover_v2_and_v3_tables(self) -> None:
        from db import migrations

        self.assertIn(2, migrations.STEPS)
        self.assertIn(3, migrations.STEPS)
        joined_v2 = " ".join(migrations.STEPS[2]).lower()
        for table in _NEW_TABLES:
            self.assertIn(f"create table if not exists {table}", joined_v2)
        self.assertIn("create view if not exists v_map_marker_detail", joined_v2)

        joined_v3 = " ".join(migrations.STEPS[3]).lower()
        for table in _V3_TABLES:
            self.assertIn(f"create table if not exists {table}", joined_v3)
        self.assertIn("create view if not exists v_point_gnss", joined_v3)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
