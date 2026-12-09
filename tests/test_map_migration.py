"""schema 迁移测试：老库（v1/v4/v6）自动升级到 v7、升级前备份、新库/升级库结构一致。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from db import migrations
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
_V4_TABLES = ("t_point_photo",)
_V5_TABLES = (
    "t_test_session",
    "t_sample_trace",
    "t_site_cell",
    "t_cell_neighbor",
    "t_geo_source",
)
_V5_VIEWS = ("v_trace_session_summary", "v_site_cell_detail")
_V7_TABLES = ("t_heatmap_scan",)


_V4_RF_EVENT_DDL = """
CREATE TABLE t_rf_event (
    event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id   INTEGER NOT NULL,
    point_id     INTEGER,
    event_time   TEXT    NOT NULL,
    event_type   TEXT    NOT NULL,
    event_detail TEXT,
    before_pci   INTEGER,
    after_pci    INTEGER,
    rsrp_before  REAL,
    sinr_before  REAL,
    FOREIGN KEY (project_id) REFERENCES t_project(project_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE SET NULL ON UPDATE CASCADE
);
"""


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


def _create_v4_db_with_event(path: Path) -> None:
    """造一个带 t_rf_event 老数据的 v4 库（验证 ALTER 路径）。"""
    _create_v1_db(path)
    conn = sqlite3.connect(str(path))
    try:
        for target in (2, 3, 4):
            migrations.apply_step(conn, target)
        conn.execute(_V4_RF_EVENT_DDL)
        conn.execute(
            "INSERT INTO t_rf_event (project_id, event_time, event_type) "
            "VALUES (1, '2026-12-08 09:00:00', 'weak_coverage')"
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

        self.assertEqual(SCHEMA_VERSION, 7)
        self.assertEqual(db.schema_version, 7)
        self.assertTrue(set(_NEW_TABLES) <= set(db.table_names()))
        self.assertTrue(set(_V3_TABLES) <= set(db.table_names()))
        self.assertTrue(set(_V4_TABLES) <= set(db.table_names()))
        self.assertTrue(set(_V5_TABLES) <= set(db.table_names()))
        self.assertTrue(set(_V7_TABLES) <= set(db.table_names()))
        self.assertIn("t_rf_event", db.table_names())
        for view in ("v_map_marker_detail", "v_point_gnss", "v_point_photo", *_V5_VIEWS):
            self.assertIn(view, db.view_names())
        self.assertEqual(db.query_scalar("SELECT site_name FROM t_project"), "老站点")
        self.assertEqual(db.query_scalar("SELECT COUNT(*) FROM t_sample_point"), 1)
        marker_columns = [str(row["name"]) for row in db.query_all("PRAGMA table_info(t_point_marker)")]
        self.assertEqual(marker_columns[-1], "gps_anchor")

        backups = sorted(self.dir.glob("survey_data.db.before-v7-*"))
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
        self.assertEqual(len(list(self.dir.glob("survey_data.db.before-v7-*"))), 1)

    def test_upgrade_v4_alters_existing_rf_event(self) -> None:
        _create_v4_db_with_event(self.path)
        db = DatabaseManager(self.path).init()
        self.addCleanup(db.close_all)

        self.assertEqual(db.schema_version, 7)
        columns = [str(row["name"]) for row in db.query_all("PRAGMA table_info(t_rf_event)")]
        self.assertEqual(columns[-1], "session_id")
        event = db.query_one("SELECT * FROM t_rf_event")
        assert event is not None
        self.assertEqual(event["event_type"], "weak_coverage")
        self.assertIsNone(event["session_id"])

        fks = [
            row
            for row in db.query_all("PRAGMA foreign_key_list(t_rf_event)")
            if row["from"] == "session_id"
        ]
        self.assertEqual(len(fks), 1)
        self.assertEqual(fks[0]["table"], "t_test_session")
        self.assertEqual(str(fks[0]["on_delete"]).upper(), "SET NULL")
        self.assertEqual(str(fks[0]["on_update"]).upper(), "CASCADE")
        self.assertEqual(len(list(self.dir.glob("survey_data.db.before-v7-*"))), 1)

    def test_fresh_and_upgraded_schema_are_identical(self) -> None:
        _create_v1_db(self.path)
        upgraded = DatabaseManager(self.path).init()
        self.addCleanup(upgraded.close_all)
        fresh = DatabaseManager(self.dir / "fresh.db").init()
        self.addCleanup(fresh.close_all)

        for table in (
            _NEW_TABLES
            + _V3_TABLES
            + _V4_TABLES
            + _V5_TABLES
            + _V7_TABLES
            + ("t_rf_event",)
        ):
            self.assertEqual(
                self._columns(fresh, table), self._columns(upgraded, table), table
            )
            self.assertEqual(self._indexes(fresh, table), self._indexes(upgraded, table))
        fresh_views = self._views(fresh)
        upgraded_views = self._views(upgraded)
        for view in ("v_map_marker_detail", "v_point_gnss", "v_point_photo", *_V5_VIEWS):
            self.assertIn(view, fresh_views)
            self.assertIn(view, upgraded_views)
            self.assertEqual(fresh_views[view], upgraded_views[view], view)

    def test_rf_event_session_foreign_key_and_set_null(self) -> None:
        _create_v1_db(self.path)
        db = DatabaseManager(self.path).init()
        self.addCleanup(db.close_all)
        project_id = int(db.query_scalar("SELECT project_id FROM t_project"))
        session_id = int(
            db.execute(
                "INSERT INTO t_test_session (project_id, session_name, start_time) "
                "VALUES (?, '测试会话', '2026-12-09 10:00:00')",
                (project_id,),
            ).lastrowid
        )
        event_id = int(
            db.execute(
                "INSERT INTO t_rf_event "
                "(project_id, event_time, event_type, session_id) "
                "VALUES (?, '2026-12-09 10:01:00', 'weak_coverage', ?)",
                (project_id, session_id),
            ).lastrowid
        )
        self.assertEqual(
            db.query_scalar("SELECT session_id FROM t_rf_event WHERE event_id = ?", (event_id,)),
            session_id,
        )
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO t_rf_event "
                "(project_id, event_time, event_type, session_id) "
                "VALUES (?, '2026-12-09 10:02:00', 'weak_coverage', 999999)",
                (project_id,),
            )
        db.execute("DELETE FROM t_test_session WHERE session_id = ?", (session_id,))
        self.assertIsNone(
            db.query_scalar("SELECT session_id FROM t_rf_event WHERE event_id = ?", (event_id,))
        )

    def test_newer_schema_version_is_rejected(self) -> None:
        fresh = DatabaseManager(self.path).init()
        self.addCleanup(fresh.close_all)
        fresh.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        fresh.close_all()

        newer = DatabaseManager(self.path)
        self.addCleanup(newer.close_all)
        with self.assertRaises(SchemaVersionError):
            newer.init()

    def test_migration_statements_cover_all_versions(self) -> None:
        from db import migrations

        self.assertIn(2, migrations.STEPS)
        self.assertIn(3, migrations.STEPS)
        self.assertIn(4, migrations.STEPS)
        self.assertIn(5, migrations.STEPS)
        self.assertIn(6, migrations.STEPS)
        self.assertIn(7, migrations.STEPS)
        joined_v2 = " ".join(migrations.STEPS[2]).lower()
        for table in _NEW_TABLES:
            self.assertIn(f"create table if not exists {table}", joined_v2)
        self.assertIn("create view if not exists v_map_marker_detail", joined_v2)

        joined_v3 = " ".join(migrations.STEPS[3]).lower()
        for table in _V3_TABLES:
            self.assertIn(f"create table if not exists {table}", joined_v3)
        self.assertIn("create view if not exists v_point_gnss", joined_v3)

        joined_v4 = " ".join(migrations.STEPS[4]).lower()
        for table in _V4_TABLES:
            self.assertIn(f"create table if not exists {table}", joined_v4)
        self.assertIn("create index if not exists idx_photo_point", joined_v4)
        self.assertIn("create view if not exists v_point_photo", joined_v4)

        joined_v5 = " ".join(migrations.STEPS[5]).lower()
        for table in _V5_TABLES:
            self.assertIn(f"create table if not exists {table}", joined_v5)
        self.assertIn("create table if not exists t_rf_event", joined_v5)
        self.assertIn("add column session_id", joined_v5)
        self.assertIn("idx_event_session", joined_v5)
        for view in _V5_VIEWS:
            self.assertIn(f"create view if not exists {view}", joined_v5)

        joined_v6 = " ".join(migrations.STEPS[6]).lower()
        self.assertIn("add column gps_anchor", joined_v6)
        self.assertIn("drop view if exists v_map_marker_detail", joined_v6)
        self.assertIn("create view if not exists v_map_marker_detail", joined_v6)

        joined_v7 = " ".join(migrations.STEPS[7]).lower()
        self.assertIn("create table if not exists t_heatmap_scan", joined_v7)
        self.assertIn("idx_heatmap_scan_map_time", joined_v7)
        self.assertIn("idx_heatmap_scan_project_time", joined_v7)

    def test_upgrade_v6_adds_heatmap_scan_without_touching_points(self) -> None:
        _create_v1_db(self.path)
        conn = sqlite3.connect(str(self.path))
        try:
            for target in (2, 3, 4, 5, 6):
                migrations.apply_step(conn, target)
            conn.execute(
                "INSERT INTO t_map_layer "
                "(project_id, floor, layer_name, image_width, image_height) "
                "VALUES (1, '1F', '平面图', 100, 80)"
            )
            conn.commit()
        finally:
            conn.close()

        db = DatabaseManager(self.path).init()
        self.addCleanup(db.close_all)
        self.assertEqual(db.schema_version, 7)
        self.assertIn("t_heatmap_scan", db.table_names())
        self.assertEqual(int(db.query_scalar("SELECT COUNT(*) FROM t_sample_point")), 1)
        self.assertEqual(int(db.query_scalar("SELECT COUNT(*) FROM t_map_layer")), 1)
        self.assertEqual(
            int(db.query_scalar("SELECT COUNT(*) FROM t_heatmap_scan")), 0
        )
        self.assertEqual(len(list(self.dir.glob("survey_data.db.before-v7-*"))), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
