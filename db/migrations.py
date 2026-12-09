"""数据库 schema 增量迁移（由 PRAGMA user_version 驱动）。

分工约定：
* ``db/schema.sql`` 是「当前版本的完整建库脚本」，新库直接执行它；
* 本模块只负责把老库从 v(n) 补齐到 v(n+1)，每一步单独事务，失败整体回滚；
* 两边的 DDL 必须保持一致，``tests/test_map_migration.py`` 会逐表比对
  （新建库 vs 升级库的表/列/索引/视图完全相同）。

升级前 ``db/database.py`` 会先做一次在线备份（``survey_data.db.before-v3-...``），
现场升级失败可以直接用备份还原。
"""

from __future__ import annotations

import sqlite3
from typing import Mapping, Sequence

from db.exceptions import DatabaseError

# ---------------------------------------------------------------------------
# v1 -> v2：地图布点（t_map_layer / t_point_marker / t_map_anchor + 视图）
# ---------------------------------------------------------------------------
_V2_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS t_map_layer (
        map_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id    INTEGER NOT NULL,
        floor         TEXT    NOT NULL DEFAULT '',
        layer_name    TEXT    NOT NULL DEFAULT '平面图',
        layer_kind    TEXT    NOT NULL DEFAULT 'floor'
                      CHECK (layer_kind IN ('floor','site','cad','geo')),
        source_format TEXT    NOT NULL DEFAULT 'png'
                      CHECK (source_format IN ('png','jpeg','bmp','tiff','pdf','dxf','dwg','wms')),
        storage_kind  TEXT    NOT NULL DEFAULT 'blob'
                      CHECK (storage_kind IN ('blob','file','remote')),
        image_data    BLOB,
        file_path     TEXT,
        original_name TEXT,
        source_page   INTEGER NOT NULL DEFAULT 1,
        page_count    INTEGER NOT NULL DEFAULT 1,
        image_width   INTEGER,
        image_height  INTEGER,
        byte_size     INTEGER,
        sha256        TEXT,
        visible       INTEGER NOT NULL DEFAULT 1 CHECK (visible IN (0,1)),
        z_order       INTEGER NOT NULL DEFAULT 0,
        opacity       REAL    NOT NULL DEFAULT 1.0 CHECK (opacity BETWEEN 0 AND 1),
        srid          INTEGER,
        geo_bounds    TEXT,
        transform     TEXT,
        scale_factor  REAL,
        scale_unit    TEXT,
        render_meta   TEXT,
        remark        TEXT,
        create_time   TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        update_time   TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (project_id) REFERENCES t_project(project_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        UNIQUE (project_id, floor, layer_name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_map_layer_project ON t_map_layer(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_map_layer_floor   ON t_map_layer(project_id, floor)",
    """
    CREATE TABLE IF NOT EXISTS t_point_marker (
        marker_id   INTEGER PRIMARY KEY AUTOINCREMENT,
        map_id      INTEGER NOT NULL,
        point_id    INTEGER NOT NULL,
        x_norm      REAL    NOT NULL CHECK (x_norm BETWEEN 0 AND 1),
        y_norm      REAL    NOT NULL CHECK (y_norm BETWEEN 0 AND 1),
        note        TEXT,
        create_time TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        update_time TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (map_id) REFERENCES t_map_layer(map_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        UNIQUE (map_id, point_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_marker_map   ON t_point_marker(map_id)",
    "CREATE INDEX IF NOT EXISTS idx_marker_point ON t_point_marker(point_id)",
    """
    CREATE TABLE IF NOT EXISTS t_map_anchor (
        anchor_id   INTEGER PRIMARY KEY AUTOINCREMENT,
        map_id      INTEGER NOT NULL,
        anchor_name TEXT    NOT NULL,
        x_norm      REAL    NOT NULL CHECK (x_norm BETWEEN 0 AND 1),
        y_norm      REAL    NOT NULL CHECK (y_norm BETWEEN 0 AND 1),
        world_x     REAL,
        world_y     REAL,
        lon         REAL,
        lat         REAL,
        create_time TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (map_id) REFERENCES t_map_layer(map_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        UNIQUE (map_id, anchor_name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_map_anchor_map ON t_map_anchor(map_id)",
    """
    CREATE VIEW IF NOT EXISTS v_map_marker_detail AS
    SELECT
        m.marker_id,
        m.map_id,
        m.point_id,
        m.x_norm,
        m.y_norm,
        m.note,
        m.update_time          AS marker_update_time,
        l.project_id,
        l.floor                AS map_floor,
        l.layer_name,
        p.floor                AS point_floor,
        p.point_name,
        p.point_type,
        p.test_status,
        p.location_desc
    FROM t_point_marker m
    JOIN t_map_layer   l ON l.map_id   = m.map_id
    JOIN t_sample_point p ON p.point_id = m.point_id
    """,
)

# ---------------------------------------------------------------------------
# v2 -> v3：GNSS 定位与卫星信息（t_gnss_sample / t_gnss_satellite + 视图）
# DDL 必须与 db/schema.sql 第 9 节逐字一致（tests/test_map_migration.py 会比对）
# ---------------------------------------------------------------------------
_V3_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS t_gnss_sample (
        gnss_id         INTEGER PRIMARY KEY AUTOINCREMENT,
        point_id        INTEGER NOT NULL,
        sample_time     TEXT    NOT NULL,
        provider        TEXT,
        latitude        REAL    CHECK (latitude  IS NULL OR latitude  BETWEEN -90  AND 90),
        longitude       REAL    CHECK (longitude IS NULL OR longitude BETWEEN -180 AND 180),
        altitude        REAL,
        accuracy_h      REAL,
        accuracy_v      REAL,
        speed           REAL,
        bearing         REAL    CHECK (bearing IS NULL OR bearing BETWEEN 0 AND 360),
        satellite_count INTEGER,
        used_in_fix     INTEGER CHECK (used_in_fix IS NULL OR used_in_fix >= 0),
        max_cn0         REAL,
        mean_cn0        REAL,
        fix_time        TEXT,
        age_s           REAL,
        source          TEXT    NOT NULL DEFAULT 'apk',
        raw_json        TEXT,
        FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
            ON DELETE CASCADE ON UPDATE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_gnss_point      ON t_gnss_sample(point_id)",
    "CREATE INDEX IF NOT EXISTS idx_gnss_point_time ON t_gnss_sample(point_id, sample_time)",
    """
    CREATE TABLE IF NOT EXISTS t_gnss_satellite (
        sat_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        gnss_id       INTEGER NOT NULL,
        constellation TEXT    NOT NULL DEFAULT 'unknown',
        svid          INTEGER,
        cn0           REAL,
        elevation     REAL    CHECK (elevation IS NULL OR elevation BETWEEN -90 AND 90),
        azimuth       REAL    CHECK (azimuth   IS NULL OR azimuth   BETWEEN 0 AND 360),
        used_in_fix   INTEGER NOT NULL DEFAULT 0 CHECK (used_in_fix IN (0,1)),
        raw_json      TEXT,
        FOREIGN KEY (gnss_id) REFERENCES t_gnss_sample(gnss_id)
            ON DELETE CASCADE ON UPDATE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_gnss_sat_gnss ON t_gnss_satellite(gnss_id)",
    "CREATE INDEX IF NOT EXISTS idx_gnss_sat_type ON t_gnss_satellite(constellation)",
    """
    CREATE VIEW IF NOT EXISTS v_point_gnss AS
    SELECT
        g.point_id,
        g.gnss_id,
        g.sample_time           AS gnss_sample_time,
        g.provider,
        g.latitude              AS gnss_latitude,
        g.longitude             AS gnss_longitude,
        g.altitude              AS gnss_altitude,
        g.accuracy_h            AS gnss_accuracy,
        g.satellite_count,
        g.used_in_fix           AS gnss_used,
        g.max_cn0,
        g.mean_cn0,
        g.fix_time              AS gnss_fix_time,
        g.age_s                 AS gnss_age_s
    FROM t_gnss_sample g
    JOIN (
        SELECT point_id, MAX(gnss_id) AS max_id
          FROM t_gnss_sample
         GROUP BY point_id
    ) latest ON latest.max_id = g.gnss_id
    """,
)

# target_version -> 从 (target_version - 1) 升级到该版本需要的语句
STEPS: Mapping[int, Sequence[str]] = {
    2: _V2_STATEMENTS,
    3: _V3_STATEMENTS,
}


def available_versions() -> tuple[int, ...]:
    """已内置的迁移目标版本（升序）。"""
    return tuple(sorted(STEPS))


def apply_step(conn: sqlite3.Connection, target: int) -> None:
    """把连接上的数据库从 target-1 升级到 target（单事务 + 写 user_version）。"""
    statements = STEPS.get(int(target))
    if not statements:
        raise DatabaseError(f"缺少 schema 迁移脚本：v{int(target) - 1} -> v{target}")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for sql in statements:
            conn.execute(sql)
        conn.execute(f"PRAGMA user_version = {int(target)}")
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:  # 事务可能已被自动结束
            pass
        raise DatabaseError(f"数据库升级失败（v{target}）：{exc}") from exc
