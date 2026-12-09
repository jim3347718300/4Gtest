"""数据库 schema 增量迁移（由 PRAGMA user_version 驱动）。

分工约定：
* ``db/schema.sql`` 是「当前版本的完整建库脚本」，新库直接执行它；
* 本模块只负责把老库从 v(n) 补齐到 v(n+1)，每一步单独事务，失败整体回滚；
* 两边的 DDL 必须保持一致，``tests/test_map_migration.py`` 会逐表比对
  （新建库 vs 升级库的表/列/索引/视图完全相同）。

升级前 ``db/database.py`` 会先做一次在线备份（``survey_data.db.before-v{目标版本}-...``），
现场升级失败可以直接用备份还原。

English: never edit a released migration in place. Add a new version block and
keep ``db/schema.sql`` in sync; the migration parity test compares both paths.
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

# ---------------------------------------------------------------------------
# v3 -> v4：点位四周照片（t_point_photo + v_point_photo，自动测试可选步骤）
# 与 schema.sql 第 10 节保持一致（tests/test_map_migration.py 会比对）
# ---------------------------------------------------------------------------
_V4_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS t_point_photo (
        photo_id     INTEGER PRIMARY KEY AUTOINCREMENT,
        point_id     INTEGER NOT NULL,
        seq          INTEGER NOT NULL CHECK (seq BETWEEN 1 AND 4),
        direction    TEXT    NOT NULL
                     CHECK (direction IN ('east','south','west','north')),
        heading      REAL    CHECK (heading IS NULL OR (heading >= 0 AND heading <= 360)),
        in_range     INTEGER CHECK (in_range IS NULL OR in_range IN (0,1)),
        file_path    TEXT    NOT NULL,
        file_name    TEXT    NOT NULL,
        mime_type    TEXT    NOT NULL DEFAULT 'image/jpeg',
        byte_size    INTEGER CHECK (byte_size IS NULL OR byte_size >= 0),
        image_width  INTEGER,
        image_height INTEGER,
        sha256       TEXT    NOT NULL,
        captured_at  TEXT    NOT NULL,
        compass_ok   INTEGER NOT NULL DEFAULT 1 CHECK (compass_ok IN (0,1)),
        source       TEXT    NOT NULL DEFAULT 'apk',
        raw_json     TEXT,
        FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        UNIQUE (point_id, direction)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_photo_point ON t_point_photo(point_id)",
    """
    CREATE VIEW IF NOT EXISTS v_point_photo AS
    SELECT
        p.point_id,
        COUNT(ph.photo_id)   AS photo_count,
        MIN(ph.captured_at)  AS first_captured_at,
        MAX(ph.captured_at)  AS last_captured_at,
        MIN(ph.compass_ok)   AS photo_compass_ok
    FROM t_sample_point p
    LEFT JOIN t_point_photo ph ON ph.point_id = p.point_id
    GROUP BY p.point_id
    """,
)

# ---------------------------------------------------------------------------
# v4 -> v5：测试会话 / 逐样本轨迹 / 基站工参 / 邻区关系 / 离线地理源
# 与 schema.sql 第 11 节保持一致（tests/test_map_migration.py 会比对）
#
# 注意：真实 v1 库不一定有 t_rf_event，所以这里先 CREATE IF NOT EXISTS
# 一份完整定义，再按列存在性决定是否 ALTER，兼容所有历史版本。
# ---------------------------------------------------------------------------
_V5_RF_EVENT_DDL = """
CREATE TABLE IF NOT EXISTS t_rf_event (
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
    session_id   INTEGER,
    FOREIGN KEY (project_id) REFERENCES t_project(project_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE SET NULL ON UPDATE CASCADE,
    FOREIGN KEY (session_id) REFERENCES t_test_session(session_id)
        ON DELETE SET NULL ON UPDATE CASCADE
)
"""

_V5_ADD_SESSION_COLUMN = (
    "ALTER TABLE t_rf_event ADD COLUMN session_id INTEGER "
    "REFERENCES t_test_session(session_id) "
    "ON DELETE SET NULL ON UPDATE CASCADE"
)

_V5_EVENT_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS t_test_session (
        session_id   INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id   INTEGER NOT NULL,
        session_name TEXT    NOT NULL DEFAULT '',
        start_time   TEXT    NOT NULL,
        end_time     TEXT,
        status       TEXT    NOT NULL DEFAULT 'running'
                     CHECK (status IN ('running','paused','finished','aborted')),
        transport    TEXT    NOT NULL DEFAULT 'adb'
                     CHECK (transport IN ('adb','wifi','manual')),
        sample_count INTEGER NOT NULL DEFAULT 0 CHECK (sample_count >= 0),
        remark       TEXT,
        create_time  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        update_time  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (project_id) REFERENCES t_project(project_id)
            ON DELETE CASCADE ON UPDATE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_session_project "
    "ON t_test_session(project_id, status, start_time)",
    _V5_RF_EVENT_DDL,
    _V5_ADD_SESSION_COLUMN,
    "CREATE INDEX IF NOT EXISTS idx_event_project_time ON t_rf_event(project_id, event_time)",
    "CREATE INDEX IF NOT EXISTS idx_event_point        ON t_rf_event(point_id)",
    "CREATE INDEX IF NOT EXISTS idx_event_type         ON t_rf_event(event_type)",
    "CREATE INDEX IF NOT EXISTS idx_event_session      ON t_rf_event(session_id)",
)

_V5_TRACE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS t_sample_trace (
        trace_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id     INTEGER NOT NULL,
        project_id     INTEGER NOT NULL,
        point_id       INTEGER,
        sample_time    TEXT    NOT NULL,
        source         TEXT    NOT NULL DEFAULT 'adb',
        rsrp           REAL,
        rsrq           REAL,
        sinr           REAL,
        rssi           REAL,
        level          INTEGER,
        pci            INTEGER CHECK (pci IS NULL OR pci BETWEEN 0 AND 503),
        ci             INTEGER,
        enb_id         INTEGER,
        tac            INTEGER,
        earfcn         INTEGER,
        band           TEXT,
        bandwidth      REAL,
        latitude       REAL    CHECK (latitude  IS NULL OR latitude  BETWEEN -90  AND 90),
        longitude      REAL    CHECK (longitude IS NULL OR longitude BETWEEN -180 AND 180),
        altitude       REAL,
        speed          REAL,
        bearing        REAL    CHECK (bearing IS NULL OR bearing BETWEEN 0 AND 360),
        accuracy_h     REAL,
        accuracy_v     REAL,
        neighbors_json TEXT,
        events_json    TEXT,
        raw_json       TEXT,
        create_time    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (session_id) REFERENCES t_test_session(session_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        FOREIGN KEY (project_id) REFERENCES t_project(project_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
            ON DELETE SET NULL ON UPDATE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trace_session ON t_sample_trace(session_id, sample_time)",
    "CREATE INDEX IF NOT EXISTS idx_trace_project ON t_sample_trace(project_id, sample_time)",
    "CREATE INDEX IF NOT EXISTS idx_trace_point   ON t_sample_trace(point_id, sample_time)",
)

_V5_SITE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS t_site_cell (
        site_cell_id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id   INTEGER NOT NULL,
        site_name    TEXT    NOT NULL DEFAULT '',
        cell_name    TEXT    NOT NULL DEFAULT '',
        pci          INTEGER NOT NULL CHECK (pci BETWEEN 0 AND 503),
        ci           INTEGER NOT NULL,
        enb_id       INTEGER,
        tac          INTEGER,
        earfcn       INTEGER,
        band         TEXT,
        bandwidth    REAL,
        longitude    REAL    CHECK (longitude IS NULL OR longitude BETWEEN -180 AND 180),
        latitude     REAL    CHECK (latitude  IS NULL OR latitude  BETWEEN -90  AND 90),
        address      TEXT,
        remark       TEXT,
        create_time  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        update_time  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (project_id) REFERENCES t_project(project_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        UNIQUE (project_id, pci, ci)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_site_cell_project ON t_site_cell(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_site_cell_pci     ON t_site_cell(project_id, pci)",
    "CREATE INDEX IF NOT EXISTS idx_site_cell_ci      ON t_site_cell(ci)",
    """
    CREATE TABLE IF NOT EXISTS t_cell_neighbor (
        neighbor_id     INTEGER PRIMARY KEY AUTOINCREMENT,
        site_cell_id    INTEGER NOT NULL,
        neighbor_pci    INTEGER NOT NULL CHECK (neighbor_pci BETWEEN 0 AND 503),
        neighbor_ci     INTEGER,
        neighbor_earfcn INTEGER NOT NULL,
        neighbor_band   TEXT,
        rsrp            REAL,
        remark          TEXT,
        create_time     TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (site_cell_id) REFERENCES t_site_cell(site_cell_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        UNIQUE (site_cell_id, neighbor_pci, neighbor_earfcn)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cell_neighbor_cell ON t_cell_neighbor(site_cell_id)",
    "CREATE INDEX IF NOT EXISTS idx_cell_neighbor_pci  ON t_cell_neighbor(neighbor_pci)",
)

_V5_GEO_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS t_geo_source (
        geo_id         INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id     INTEGER NOT NULL,
        source_name    TEXT    NOT NULL,
        source_kind    TEXT    NOT NULL DEFAULT 'wgs84'
                       CHECK (source_kind IN ('wgs84','gcj02','bd09','image')),
        file_path      TEXT,
        url            TEXT,
        bounds_json    TEXT,
        transform_json TEXT,
        remark         TEXT,
        create_time    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        update_time    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (project_id) REFERENCES t_project(project_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        UNIQUE (project_id, source_name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_geo_source_project ON t_geo_source(project_id)",
)

_V5_VIEW_STATEMENTS: tuple[str, ...] = (
    """
    CREATE VIEW IF NOT EXISTS v_trace_session_summary AS
    SELECT
        s.session_id,
        s.project_id,
        s.session_name,
        s.start_time,
        s.end_time,
        s.status,
        s.transport,
        COUNT(t.trace_id)          AS trace_count,
        COUNT(DISTINCT t.point_id) AS point_count,
        MIN(t.sample_time)         AS first_sample_time,
        MAX(t.sample_time)         AS last_sample_time,
        ROUND(AVG(t.rsrp), 2)      AS rsrp_avg,
        ROUND(AVG(t.sinr), 2)      AS sinr_avg,
        s.sample_count,
        s.remark,
        s.create_time,
        s.update_time
    FROM t_test_session s
    LEFT JOIN t_sample_trace t ON t.session_id = s.session_id
    GROUP BY s.session_id
    """,
    """
    CREATE VIEW IF NOT EXISTS v_site_cell_detail AS
    SELECT
        c.*,
        COALESCE(n.neighbor_count, 0) AS neighbor_count
    FROM t_site_cell c
    LEFT JOIN (
        SELECT site_cell_id, COUNT(*) AS neighbor_count
          FROM t_cell_neighbor
         GROUP BY site_cell_id
    ) n ON n.site_cell_id = c.site_cell_id
    """,
)

_V5_STATEMENTS: tuple[str, ...] = (
    _V5_EVENT_STATEMENTS
    + _V5_TRACE_STATEMENTS
    + _V5_SITE_STATEMENTS
    + _V5_GEO_STATEMENTS
    + _V5_VIEW_STATEMENTS
)

# ---------------------------------------------------------------------------
# v5 -> v6：室内 GPS 配准基点
#
# 现场需求：室内没有可用 GPS 轨迹时，在平面图靠窗位置选 3 个以上「GPS 基点」，
# 用相似变换（缩放 + 旋转 + 平移）把经纬度换算到平面图像素，生成相对热力图。
# 这里只在标记表上增加一个布尔位；配准矩阵仍保存在 t_map_layer.transform，
# 锚点快照仍写入 t_map_anchor，避免再引入一套重复的坐标表。
# 与 schema.sql 第 8 节保持一致（tests/test_map_migration.py 会比对）。
# ---------------------------------------------------------------------------
_V6_ADD_MARKER_COLUMN = (
    "ALTER TABLE t_point_marker ADD COLUMN gps_anchor INTEGER NOT NULL DEFAULT 0 "
    "CHECK (gps_anchor IN (0,1))"
)

_V6_STATEMENTS: tuple[str, ...] = (
    _V6_ADD_MARKER_COLUMN,
    "DROP VIEW IF EXISTS v_map_marker_detail",
    """
    CREATE VIEW IF NOT EXISTS v_map_marker_detail AS
    SELECT
        m.marker_id,
        m.map_id,
        m.point_id,
        m.x_norm,
        m.y_norm,
        m.note,
        m.gps_anchor,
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
# v6 -> v7：室内扫图采样（GPS 定位 + 射频指标，只服务热力图插值）
#
# 现场需求：室内没有固定点位可测的区域，沿路线边走边采，样本只用于生成
# 相对热力图，不生成伪点位、不写逐样本轨迹，也不参与点位测试统计。
# 与 schema.sql 第 12 节保持一致（tests/test_map_migration.py 会比对）。
# ---------------------------------------------------------------------------
_V7_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS t_heatmap_scan (
        scan_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id     INTEGER NOT NULL,
        map_id         INTEGER NOT NULL,
        sample_time    TEXT    NOT NULL,
        source         TEXT    NOT NULL DEFAULT 'adb',
        rsrp           REAL,
        rsrq           REAL,
        sinr           REAL,
        rssi           REAL,
        level          INTEGER,
        pci            INTEGER CHECK (pci IS NULL OR pci BETWEEN 0 AND 503),
        ci             INTEGER,
        enb_id         INTEGER,
        tac            INTEGER,
        earfcn         INTEGER,
        band           TEXT,
        bandwidth      REAL,
        latitude       REAL    NOT NULL CHECK (latitude  BETWEEN -90  AND 90),
        longitude      REAL    NOT NULL CHECK (longitude BETWEEN -180 AND 180),
        altitude       REAL,
        speed          REAL,
        bearing        REAL    CHECK (bearing IS NULL OR bearing BETWEEN 0 AND 360),
        accuracy_h     REAL,
        accuracy_v     REAL,
        neighbors_json TEXT,
        raw_json       TEXT,
        create_time    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        FOREIGN KEY (project_id) REFERENCES t_project(project_id)
            ON DELETE CASCADE ON UPDATE CASCADE,
        FOREIGN KEY (map_id) REFERENCES t_map_layer(map_id)
            ON DELETE CASCADE ON UPDATE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_heatmap_scan_map_time "
    "ON t_heatmap_scan(map_id, sample_time)",
    "CREATE INDEX IF NOT EXISTS idx_heatmap_scan_project_time "
    "ON t_heatmap_scan(project_id, sample_time)",
)

# target_version -> 从 (target_version - 1) 升级到该版本需要的语句
STEPS: Mapping[int, Sequence[str]] = {
    2: _V2_STATEMENTS,
    3: _V3_STATEMENTS,
    4: _V4_STATEMENTS,
    5: _V5_STATEMENTS,
    6: _V6_STATEMENTS,
    7: _V7_STATEMENTS,
}

# 兼容旧库缺列 / 重复执行：这些 ALTER 只在列不存在时执行。
_CONDITIONAL_ALTERS: Mapping[str, tuple[str, str]] = {
    _V5_ADD_SESSION_COLUMN: ("t_rf_event", "session_id"),
    _V6_ADD_MARKER_COLUMN: ("t_point_marker", "gps_anchor"),
}


def available_versions() -> tuple[int, ...]:
    """已内置的迁移目标版本（升序）。"""
    return tuple(sorted(STEPS))


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """判断表里是否已有某列（用于兼容 v1 库缺表 / 重复执行的情况）。"""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(str(row[1]) == column for row in rows)


def apply_step(conn: sqlite3.Connection, target: int) -> None:
    """把连接上的数据库从 target-1 升级到 target（单事务 + 写 user_version）。"""
    statements = STEPS.get(int(target))
    if not statements:
        raise DatabaseError(f"缺少 schema 迁移脚本：v{int(target) - 1} -> v{target}")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for sql in statements:
            # v1 库可能没有 t_rf_event：上面的 CREATE IF NOT EXISTS 已补全；
            # 若列已存在则跳过 ALTER，避免 duplicate column name。
            conditional = _CONDITIONAL_ALTERS.get(sql)
            if conditional is not None and _has_column(conn, *conditional):
                continue
            conn.execute(sql)
        conn.execute(f"PRAGMA user_version = {int(target)}")
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:  # 事务可能已被自动结束
            pass
        raise DatabaseError(f"数据库升级失败（v{target}）：{exc}") from exc
