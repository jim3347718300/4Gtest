-- =====================================================================
-- 4G 射频信号全量采集工具 —— SQLite 数据库初始化脚本
-- 数据库文件：survey_data.db（随软件目录存放）
-- schema 版本：7（由 database.py 写入 PRAGMA user_version；
--               v1~v6 老库由 db/migrations.py 在启动时自动升级并保留备份）
--
-- 设计约定：
--   * 枚举类字段一律存英文码（见 db/models.py 的中英映射），中文只在 UI/导出层出现
--   * 时间统一 TEXT，格式 'YYYY-MM-DD HH:MM:SS'（本地时间，可直接回填勘测表 2）
--   * 布尔量用 INTEGER 0/1；主键 INTEGER PRIMARY KEY AUTOINCREMENT
--   * 外键一律 ON DELETE CASCADE，删工程即删全部从属数据
--   * 脚本幂等（IF NOT EXISTS），事务由 database.py 包裹执行
--   * 兼容《室内分布工程勘测表 2》：楼层/点位/RSRP/RSRQ/SINR/上传下载/Ping/拨测/MOS 全覆盖
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. t_project 工程基础信息表
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_project (
    project_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    project_no   TEXT    NOT NULL UNIQUE,                                   -- 工程编号
    survey_time  TEXT    NOT NULL,                                          -- 勘测时间
    site_name    TEXT    NOT NULL,                                          -- 站点名称
    tester       TEXT,                                                      -- 测试人员
    test_device  TEXT,                                                      -- 测试终端（手机型号/序列号）
    operator     TEXT    CHECK (operator IS NULL OR operator IN ('cmcc','cucc','ctcc','other')),
    test_spec    TEXT,                                                      -- 测试规范（如 "室内分布工程勘测表2"）
    create_time  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    update_time  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    status       TEXT    NOT NULL DEFAULT 'draft'
                 CHECK (status IN ('draft','testing','paused','completed','archived'))
);

CREATE INDEX IF NOT EXISTS idx_project_status      ON t_project(status);
CREATE INDEX IF NOT EXISTS idx_project_survey_time ON t_project(survey_time);

-- update_time 自动刷新（显式赋值 update_time 时不覆盖）
CREATE TRIGGER IF NOT EXISTS trg_project_touch_update_time
AFTER UPDATE ON t_project
FOR EACH ROW
WHEN NEW.update_time = OLD.update_time
BEGIN
    UPDATE t_project
       SET update_time = datetime('now','localtime')
     WHERE project_id = NEW.project_id;
END;

-- ---------------------------------------------------------------------
-- 2. t_sample_point 采样点信息表（与工程 1:N）
--    floor 用 NOT NULL DEFAULT '' 而不是 NULL，否则 UNIQUE 约束会失效
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_sample_point (
    point_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id    INTEGER NOT NULL,
    floor         TEXT    NOT NULL DEFAULT '',                              -- 楼层：B1/1F/2F
    point_name    TEXT    NOT NULL,                                         -- 点位名称
    point_type    TEXT    NOT NULL DEFAULT 'indoor'
                  CHECK (point_type IN ('indoor','outdoor','elevator','garage','corridor','public','other')),
    location_desc TEXT,                                                     -- 位置描述
    remark        TEXT,                                                     -- 备注
    test_status   TEXT    NOT NULL DEFAULT 'pending'
                  CHECK (test_status IN ('pending','testing','done','failed','skipped')),
    FOREIGN KEY (project_id) REFERENCES t_project(project_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    UNIQUE (project_id, floor, point_name)                                  -- 导入去重 / 断点续测幂等
);

CREATE INDEX IF NOT EXISTS idx_point_project        ON t_sample_point(project_id);
CREATE INDEX IF NOT EXISTS idx_point_project_status ON t_sample_point(project_id, test_status);
CREATE INDEX IF NOT EXISTS idx_point_floor          ON t_sample_point(project_id, floor);

-- ---------------------------------------------------------------------
-- 3. t_lte_serving_cell 服务小区 4G 全量射频数据表（与采样点 1:N）
--    mnc 用 TEXT 保存 '00'/'07'/'11' 等前导零
--    raw_json 保存原始解析报文，为 5G / 新字段扩展留出无损通道
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_lte_serving_cell (
    record_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    point_id       INTEGER NOT NULL,
    sample_time    TEXT    NOT NULL,                                        -- 采样时刻
    network_mode   TEXT    NOT NULL DEFAULT 'LTE' CHECK (network_mode IN ('LTE','LTE-A')),
    mcc            INTEGER,                                                 -- 移动国家码 460
    mnc            TEXT,                                                    -- 移动网络码 '00'/'07'/'11'
    enb_id         INTEGER,                                                 -- eNB ID
    ci             INTEGER,                                                 -- Cell Identity (28bit)
    pci            INTEGER CHECK (pci IS NULL OR (pci BETWEEN 0 AND 503)),
    tac            INTEGER,                                                 -- Tracking Area Code
    earfcn_dl      INTEGER,                                                 -- 下行频点
    earfcn_ul      INTEGER,                                                 -- 上行频点（部分终端不上报）
    band           TEXT,                                                    -- 频段 B1/B3/B8/B38/B39/B40/B41
    bandwidth      REAL,                                                    -- 带宽 MHz
    rsrp           REAL,                                                    -- 参考信号接收功率 dBm
    rsrq           REAL,                                                    -- 参考信号接收质量 dB
    sinr           REAL,                                                    -- 信干噪比 dB
    rssi           REAL,                                                    -- 接收信号强度 dBm
    tx_power       REAL,                                                    -- PUSCH 发射功率 dBm
    ta             INTEGER,                                                 -- Timing Advance
    mimo_rank      INTEGER,                                                 -- MIMO 层数
    dl_modulation  TEXT,                                                    -- 下行调制方式
    ul_modulation  TEXT,                                                    -- 上行调制方式
    prb_count      INTEGER,                                                 -- 调度 PRB 数
    mac_throughput REAL,                                                    -- MAC 层吞吐率 Mbps
    bler           REAL,                                                    -- 误块率（0~1 比例）
    sample_count   INTEGER NOT NULL DEFAULT 1,                              -- 合并采样次数
    raw_json       TEXT,                                                    -- 原始数据（JSON）
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_serving_point      ON t_lte_serving_cell(point_id);
CREATE INDEX IF NOT EXISTS idx_serving_point_time ON t_lte_serving_cell(point_id, sample_time);
CREATE INDEX IF NOT EXISTS idx_serving_ci         ON t_lte_serving_cell(ci);
CREATE INDEX IF NOT EXISTS idx_serving_earfcn     ON t_lte_serving_cell(earfcn_dl);

-- ---------------------------------------------------------------------
-- 4. t_lte_neighbor_cell 邻小区 4G 测量数据表（与采样点 1:N）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_lte_neighbor_cell (
    neighbor_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    point_id               INTEGER NOT NULL,
    sample_time            TEXT    NOT NULL,
    pci                    INTEGER NOT NULL CHECK (pci BETWEEN 0 AND 503),
    earfcn                 INTEGER,
    band                   TEXT,
    rsrp                   REAL,
    rsrq                   REAL,
    priority               INTEGER,                                         -- 重选优先级 0~7
    is_same_freq           INTEGER NOT NULL DEFAULT 1 CHECK (is_same_freq IN (0,1)),
    is_handover_candidate  INTEGER NOT NULL DEFAULT 0 CHECK (is_handover_candidate IN (0,1)),
    raw_json               TEXT,
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_neighbor_point      ON t_lte_neighbor_cell(point_id);
CREATE INDEX IF NOT EXISTS idx_neighbor_point_time ON t_lte_neighbor_cell(point_id, sample_time);
CREATE INDEX IF NOT EXISTS idx_neighbor_point_pci  ON t_lte_neighbor_cell(point_id, pci);
CREATE INDEX IF NOT EXISTS idx_neighbor_pci        ON t_lte_neighbor_cell(pci);

-- ---------------------------------------------------------------------
-- 5. t_performance_test 网络性能测试表（与采样点 1:1）
--    point_id UNIQUE 即一对一约束 + 索引，写入用 ON CONFLICT 覆盖
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_performance_test (
    perf_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    point_id        INTEGER NOT NULL UNIQUE,
    ping_avg        REAL,                                                   -- 平均时延 ms
    ping_loss       REAL,                                                   -- 丢包率 %
    upload_speed    REAL,                                                   -- 上传速率 Mbps
    download_speed  REAL,                                                   -- 下载速率 Mbps
    test_time       TEXT    NOT NULL,
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_perf_point ON t_performance_test(point_id);

-- ---------------------------------------------------------------------
-- 6. t_voice_call_test 语音通话拨测表（与采样点 1:N）
--    call_quality 存 MOS（1.0~5.0）；call_result 为勘测表 2 的接通情况口径
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_voice_call_test (
    call_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    point_id      INTEGER NOT NULL,
    call_index    INTEGER NOT NULL DEFAULT 1,                               -- 第几次拨测
    call_duration REAL,                                                     -- 通话时长 秒
    call_quality  REAL CHECK (call_quality IS NULL OR (call_quality BETWEEN 1.0 AND 5.0)),
    call_result   TEXT CHECK (call_result IS NULL
                              OR call_result IN ('connected','no_answer','dropped','one_way')),
    test_time     TEXT    NOT NULL,
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    UNIQUE (point_id, call_index)
);

CREATE INDEX IF NOT EXISTS idx_voice_point       ON t_voice_call_test(point_id);
CREATE INDEX IF NOT EXISTS idx_voice_point_index ON t_voice_call_test(point_id, call_index);

-- ---------------------------------------------------------------------
-- 7. t_rf_event 射频异常事件表（与工程 1:N，可定位到采样点）
--    event_type 不做 CHECK 约束：弱覆盖/PCI冲突/切换失败/掉话/干扰/越区 后续会扩展，
--    取值由 db/models.py 的 EVENT_TYPE 常量 + service 层校验保证
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_rf_event (
    event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id   INTEGER NOT NULL,
    point_id     INTEGER,                                                   -- 可选：事件关联采样点
    event_time   TEXT    NOT NULL,
    event_type   TEXT    NOT NULL,
    event_detail TEXT,
    before_pci   INTEGER,
    after_pci    INTEGER,
    rsrp_before  REAL,
    sinr_before  REAL,
    session_id   INTEGER,                                                   -- v5：所属测试会话（可为空，兼容老事件）
    FOREIGN KEY (project_id) REFERENCES t_project(project_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE SET NULL ON UPDATE CASCADE,
    FOREIGN KEY (session_id) REFERENCES t_test_session(session_id)
        ON DELETE SET NULL ON UPDATE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_event_project_time ON t_rf_event(project_id, event_time);
CREATE INDEX IF NOT EXISTS idx_event_point        ON t_rf_event(point_id);
CREATE INDEX IF NOT EXISTS idx_event_type         ON t_rf_event(event_type);
CREATE INDEX IF NOT EXISTS idx_event_session      ON t_rf_event(session_id);

-- =====================================================================
-- 只读视图（界面列表 / 统计 / 导出统一从这里取数，不额外增加表）
-- =====================================================================
CREATE VIEW IF NOT EXISTS v_point_serving_summary AS
SELECT
    p.point_id,
    p.project_id,
    p.floor,
    p.point_name,
    p.point_type,
    p.test_status,
    COUNT(s.record_id)                       AS serving_sample_cnt,
    ROUND(AVG(s.rsrp), 2)                    AS rsrp_avg,
    ROUND(MIN(s.rsrp), 2)                    AS rsrp_min,
    ROUND(MAX(s.rsrp), 2)                    AS rsrp_max,
    ROUND(AVG(s.rsrq), 2)                    AS rsrq_avg,
    ROUND(AVG(s.sinr), 2)                    AS sinr_avg,
    ROUND(AVG(s.mac_throughput), 2)          AS dl_throughput_avg,
    MAX(s.sample_time)                       AS last_sample_time
FROM t_sample_point p
LEFT JOIN t_lte_serving_cell s ON s.point_id = p.point_id
GROUP BY p.point_id;

CREATE VIEW IF NOT EXISTS v_point_full AS
SELECT
    vs.point_id,
    vs.project_id,
    vs.floor,
    vs.point_name,
    vs.point_type,
    vs.test_status,
    vs.serving_sample_cnt,
    vs.rsrp_avg,
    vs.rsrp_min,
    vs.rsrp_max,
    vs.rsrq_avg,
    vs.sinr_avg,
    vs.dl_throughput_avg,
    vs.last_sample_time,
    pf.ping_avg,
    pf.ping_loss,
    pf.upload_speed,
    pf.download_speed,
    pf.test_time                             AS perf_test_time,
    COALESCE(vc.call_cnt, 0)                 AS call_cnt,
    COALESCE(vc.call_ok_cnt, 0)              AS call_ok_cnt,
    vc.avg_call_quality
FROM v_point_serving_summary vs
LEFT JOIN t_performance_test pf ON pf.point_id = vs.point_id
LEFT JOIN (
    SELECT point_id,
           COUNT(*)                                                    AS call_cnt,
           SUM(CASE WHEN call_result = 'connected' THEN 1 ELSE 0 END)  AS call_ok_cnt,
           ROUND(AVG(call_quality), 2)                                 AS avg_call_quality
    FROM t_voice_call_test
    GROUP BY point_id
) vc ON vc.point_id = vs.point_id;

CREATE VIEW IF NOT EXISTS v_project_summary AS
SELECT
    pj.project_id,
    pj.project_no,
    pj.site_name,
    pj.operator,
    pj.survey_time,
    pj.status,
    COUNT(p.point_id)                                                AS point_total,
    SUM(CASE WHEN p.test_status = 'done'    THEN 1 ELSE 0 END)       AS point_done,
    SUM(CASE WHEN p.test_status = 'pending' THEN 1 ELSE 0 END)       AS point_pending,
    SUM(CASE WHEN p.test_status = 'failed'  THEN 1 ELSE 0 END)       AS point_failed,
    pj.update_time
FROM t_project pj
LEFT JOIN t_sample_point p ON p.project_id = pj.project_id
GROUP BY pj.project_id;

-- =====================================================================
-- 8. 地图布点（schema v2 新增）
--
-- 现场需求：把楼层平面图导进来，在图上点一下就把 t_sample_point 里的点位
-- 摆到对应位置，方便选点、看图核对覆盖。坐标一律用归一化值 0~1
-- （换成像素/缩放都不影响已有标记）。
--
-- 渲染范围：图片（PNG/JPEG/BMP/TIFF）+ PDF 由 GUI 转成 PNG 后入库；
-- DXF/DWG 只预留 source_format 取值与 MapService 接口，不做渲染。
-- v6 起 srid/geo_bounds/transform、t_map_anchor 用于室内 GPS 基点相似变换配准。
-- =====================================================================

-- ---------------------------------------------------------------------
-- 8.1 t_map_layer 楼层平面图（与工程 1:N，同工程同楼层同名称唯一）
--     image_data 存整张图；列表查询不读该列（见 MapLayerDAO.META_COLUMNS）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_map_layer (
    map_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id    INTEGER NOT NULL,
    floor         TEXT    NOT NULL DEFAULT '',                              -- 楼层：B1/1F；空串表示站点总图
    layer_name    TEXT    NOT NULL DEFAULT '平面图',                        -- 同楼层可叠多张图（底图/标注）
    layer_kind    TEXT    NOT NULL DEFAULT 'floor'
                  CHECK (layer_kind IN ('floor','site','cad','geo')),
    source_format TEXT    NOT NULL DEFAULT 'png'
                  CHECK (source_format IN ('png','jpeg','bmp','tiff','pdf','dxf','dwg','wms')),
    storage_kind  TEXT    NOT NULL DEFAULT 'blob'
                  CHECK (storage_kind IN ('blob','file','remote')),
    image_data    BLOB,                                                     -- storage_kind = blob 时的位图
    file_path     TEXT,                                                     -- 外链文件 / 远程地址
    original_name TEXT,                                                     -- 导入时的原始文件名
    source_page   INTEGER NOT NULL DEFAULT 1,                               -- PDF 取第几页（渲染后入库）
    page_count    INTEGER NOT NULL DEFAULT 1,                               -- 源文件总页数（提示用）
    image_width   INTEGER,                                                  -- 像素宽
    image_height  INTEGER,                                                  -- 像素高
    byte_size     INTEGER,                                                  -- 位图字节数
    sha256        TEXT,                                                     -- 位图校验/去重
    visible       INTEGER NOT NULL DEFAULT 1 CHECK (visible IN (0,1)),
    z_order       INTEGER NOT NULL DEFAULT 0,                               -- 叠放顺序，大的在上
    opacity       REAL    NOT NULL DEFAULT 1.0 CHECK (opacity BETWEEN 0 AND 1),
    srid          INTEGER,                                                  -- 预留：空间参考系
    geo_bounds    TEXT,                                                     -- 预留：'minLon,minLat,maxLon,maxLat'
    transform     TEXT,                                                     -- 预留：旋转/缩放/平移参数（JSON）
    scale_factor  REAL,                                                     -- 预留：1 像素对应的实地长度
    scale_unit    TEXT,                                                     -- 预留：m / km
    render_meta   TEXT,                                                     -- 渲染信息（PDF 页码/缩放比，JSON）
    remark        TEXT,
    create_time   TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    update_time   TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (project_id) REFERENCES t_project(project_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    UNIQUE (project_id, floor, layer_name)
);

CREATE INDEX IF NOT EXISTS idx_map_layer_project ON t_map_layer(project_id);
CREATE INDEX IF NOT EXISTS idx_map_layer_floor   ON t_map_layer(project_id, floor);

-- ---------------------------------------------------------------------
-- 8.2 t_point_marker 图上点位标记（与图层、采样点均为 N:1）
--     同一图层里一个采样点只能有一个标记：UNIQUE(map_id, point_id)
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_point_marker (
    marker_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id      INTEGER NOT NULL,
    point_id    INTEGER NOT NULL,
    x_norm      REAL    NOT NULL CHECK (x_norm BETWEEN 0 AND 1),            -- 0=左边缘 1=右边缘
    y_norm      REAL    NOT NULL CHECK (y_norm BETWEEN 0 AND 1),            -- 0=上边缘 1=下边缘
    note        TEXT,
    create_time TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    update_time TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    gps_anchor  INTEGER NOT NULL DEFAULT 0 CHECK (gps_anchor IN (0,1)),    -- v6：靠窗 GPS 配准基点
    FOREIGN KEY (map_id) REFERENCES t_map_layer(map_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    UNIQUE (map_id, point_id)
);

CREATE INDEX IF NOT EXISTS idx_marker_map   ON t_point_marker(map_id);
CREATE INDEX IF NOT EXISTS idx_marker_point ON t_point_marker(point_id);

-- ---------------------------------------------------------------------
-- 8.3 t_map_anchor 配准控制点快照（v6：每次重算后整体重写）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_map_anchor (
    anchor_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    map_id      INTEGER NOT NULL,
    anchor_name TEXT    NOT NULL,
    x_norm      REAL    NOT NULL CHECK (x_norm BETWEEN 0 AND 1),
    y_norm      REAL    NOT NULL CHECK (y_norm BETWEEN 0 AND 1),
    world_x     REAL,                                                       -- 预留：工程坐标 X
    world_y     REAL,                                                       -- 预留：工程坐标 Y
    lon         REAL,                                                       -- 预留：经度
    lat         REAL,                                                       -- 预留：纬度
    create_time TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (map_id) REFERENCES t_map_layer(map_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    UNIQUE (map_id, anchor_name)
);

CREATE INDEX IF NOT EXISTS idx_map_anchor_map ON t_map_anchor(map_id);

-- ---------------------------------------------------------------------
-- 8.4 视图：图上标记 + 点位信息（列表/导出统一从这里取，避免页面拼 SQL）
-- ---------------------------------------------------------------------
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
JOIN t_sample_point p ON p.point_id = m.point_id;

-- =====================================================================
-- 9. GNSS 定位与卫星信息（schema v3 新增）
--
-- 现场需求：勘测表 2 只记「位置描述」，复核时无法还原测试点位的经纬度；
-- 手机侧（辅助 APK）读取 LocationManager 的最近一次定位 + GnssStatus 的
-- 卫星列表，随采样点一起入库，实时分析页同时展示。
--
-- 口径约定：
--   * 拿不到定位时整行不写（不写 0,0 冒充），界面显示「未采集」；
--   * 采样点每完成一次采集覆盖该点旧的定位记录（replace 语义与射频数据一致）；
--   * raw_json 保留 APK 原始 gnss 片段，便于后续扩展星级/载噪比字段。
-- =====================================================================

-- ---------------------------------------------------------------------
-- 9.1 t_gnss_sample 定位结果（与采样点 1:N，界面只取最新一条）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_gnss_sample (
    gnss_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    point_id        INTEGER NOT NULL,
    sample_time     TEXT    NOT NULL,                                       -- 入库时刻
    provider        TEXT,                                                    -- gps / network / fused
    latitude        REAL    CHECK (latitude  IS NULL OR latitude  BETWEEN -90  AND 90),
    longitude       REAL    CHECK (longitude IS NULL OR longitude BETWEEN -180 AND 180),
    altitude        REAL,                                                    -- 海拔 m（WGS84 椭球高）
    accuracy_h      REAL,                                                    -- 水平精度 m
    accuracy_v      REAL,                                                    -- 垂直精度 m
    speed           REAL,                                                    -- 速度 m/s
    bearing         REAL    CHECK (bearing IS NULL OR bearing BETWEEN 0 AND 360),
    satellite_count INTEGER,                                                 -- 可见卫星数
    used_in_fix     INTEGER CHECK (used_in_fix IS NULL OR used_in_fix >= 0),    -- 参与定位的卫星数
    max_cn0         REAL,                                                    -- 最强载噪比 dBHz
    mean_cn0        REAL,                                                    -- 平均载噪比 dBHz
    fix_time        TEXT,                                                    -- 定位时刻（设备时间）
    age_s           REAL,                                                    -- 定位缓存年龄 s
    source          TEXT    NOT NULL DEFAULT 'apk',
    raw_json        TEXT,
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_gnss_point      ON t_gnss_sample(point_id);
CREATE INDEX IF NOT EXISTS idx_gnss_point_time ON t_gnss_sample(point_id, sample_time);

-- ---------------------------------------------------------------------
-- 9.2 t_gnss_satellite 单颗卫星（与 t_gnss_sample 1:N）
--     constellation 存英文码：gps/sbas/glonass/qzss/beidou/galileo/irnss/unknown
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_gnss_satellite (
    sat_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    gnss_id       INTEGER NOT NULL,
    constellation TEXT    NOT NULL DEFAULT 'unknown',
    svid          INTEGER,                                                   -- 星座内卫星编号
    cn0           REAL,                                                      -- 载噪比 dBHz
    elevation     REAL    CHECK (elevation IS NULL OR elevation BETWEEN -90 AND 90),
    azimuth       REAL    CHECK (azimuth   IS NULL OR azimuth   BETWEEN 0 AND 360),
    used_in_fix   INTEGER NOT NULL DEFAULT 0 CHECK (used_in_fix IN (0,1)),
    raw_json      TEXT,
    FOREIGN KEY (gnss_id) REFERENCES t_gnss_sample(gnss_id)
        ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_gnss_sat_gnss ON t_gnss_satellite(gnss_id);
CREATE INDEX IF NOT EXISTS idx_gnss_sat_type ON t_gnss_satellite(constellation);

-- ---------------------------------------------------------------------
-- 9.3 v_point_gnss 每个点位的最新定位（点位列表 / 导出直接 JOIN）
-- ---------------------------------------------------------------------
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
) latest ON latest.max_id = g.gnss_id;

-- =====================================================================
-- 10. 点位四周照片（schema v4 新增；自动测试里的可选步骤）
--
-- 现场需求：采样点除了射频/性能，还要留「东西南北」四个方向的现场照片，
-- 便于复核点位位置、遮挡与施工环境；照片由手机端 APK 弹相机 + 指南针
-- 按象限各拍一张（东 45°~135°、南 135°~225°、西 225°~315°、北 315°~45°），
-- PC 端 adb pull 后重新计算 SHA-256 入库，保证照片可校验、不可抵赖。
--
-- 口径约定：
--   * 一个点位最多 4 行（UNIQUE(point_id, direction)），重新采集覆盖旧照片；
--   * 照片文件放在软件目录 photos/ 下，库里只存相对路径 + SHA-256；
--   * 没有指南针/朝向跑出象限时仍允许拍，用 in_range=0 标记；
--   * 未勾选「采集四周照片」时不写任何行，界面显示「未采集」。
-- =====================================================================

-- ---------------------------------------------------------------------
-- 10.1 t_point_photo 单张方向照片（与采样点 1:N）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_point_photo (
    photo_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    point_id     INTEGER NOT NULL,
    seq          INTEGER NOT NULL CHECK (seq BETWEEN 1 AND 4),              -- 拍摄顺序 1~4
    direction    TEXT    NOT NULL
                 CHECK (direction IN ('east','south','west','north')),     -- 东/南/西/北
    heading      REAL    CHECK (heading IS NULL OR (heading >= 0 AND heading <= 360)),
    in_range     INTEGER CHECK (in_range IS NULL OR in_range IN (0,1)),    -- 朝向是否落在目标象限
    file_path    TEXT    NOT NULL,                                          -- 相对软件目录
    file_name    TEXT    NOT NULL,
    mime_type    TEXT    NOT NULL DEFAULT 'image/jpeg',
    byte_size    INTEGER CHECK (byte_size IS NULL OR byte_size >= 0),
    image_width  INTEGER,
    image_height INTEGER,
    sha256       TEXT    NOT NULL,                                          -- PC 端对拉回文件重算
    captured_at  TEXT    NOT NULL,                                          -- 设备拍摄时间
    compass_ok   INTEGER NOT NULL DEFAULT 1 CHECK (compass_ok IN (0,1)),   -- 是否有指南针数据
    source       TEXT    NOT NULL DEFAULT 'apk',
    raw_json     TEXT,
    FOREIGN KEY (point_id) REFERENCES t_sample_point(point_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    UNIQUE (point_id, direction)
);

CREATE INDEX IF NOT EXISTS idx_photo_point ON t_point_photo(point_id);

-- ---------------------------------------------------------------------
-- 10.2 v_point_photo 每个点位的照片汇总（点位列表直接 JOIN）
-- ---------------------------------------------------------------------
CREATE VIEW IF NOT EXISTS v_point_photo AS
SELECT
    p.point_id,
    COUNT(ph.photo_id)   AS photo_count,
    MIN(ph.captured_at)  AS first_captured_at,
    MAX(ph.captured_at)  AS last_captured_at,
    MIN(ph.compass_ok)   AS photo_compass_ok
FROM t_sample_point p
LEFT JOIN t_point_photo ph ON ph.point_id = p.point_id
GROUP BY p.point_id;


-- =====================================================================
-- 11. 测试会话、逐样本轨迹、基站工参与离线地理源（schema v5 新增）
--
-- 现场需求：
--   * 测试过程按「会话」组织，一个工程可多次跑，轨迹按样本逐条留存；
--   * 基站工参与邻区关系独立维护，便于 PCI/CI 回填和邻区核查；
--   * 离线地理底图单独登记，支持 WGS84 / GCJ-02 / BD-09 坐标源。
--
-- 口径约定：
--   * 轨迹表是采样时点的扁平快照，不改写 t_lte_serving_cell 等原始表；
--   * 删除会话级联删除轨迹；删除采样点只把轨迹 point_id 置空，保留历史；
--   * 会话 transport 预留 wifi，本轮只启用 adb。
-- =====================================================================

-- ---------------------------------------------------------------------
-- 11.1 t_test_session 测试会话（与工程 1:N）
-- ---------------------------------------------------------------------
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
);

CREATE INDEX IF NOT EXISTS idx_session_project
    ON t_test_session(project_id, status, start_time);

-- ---------------------------------------------------------------------
-- 11.2 t_sample_trace 逐样本轨迹（与测试会话 1:N）
--     一条记录对应一次采样快照；neighbors_json/events_json 保留当次明细，
--     轨迹回放和上图不再反查原始采样表。
-- ---------------------------------------------------------------------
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
);

CREATE INDEX IF NOT EXISTS idx_trace_session ON t_sample_trace(session_id, sample_time);
CREATE INDEX IF NOT EXISTS idx_trace_project ON t_sample_trace(project_id, sample_time);
CREATE INDEX IF NOT EXISTS idx_trace_point   ON t_sample_trace(point_id, sample_time);

-- ---------------------------------------------------------------------
-- 11.3 t_site_cell 基站工参库（与工程 1:N）
--     一个小区的唯一标识按 (project_id, pci, ci) 约束，导入时可 UPSERT。
-- ---------------------------------------------------------------------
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
);

CREATE INDEX IF NOT EXISTS idx_site_cell_project ON t_site_cell(project_id);
CREATE INDEX IF NOT EXISTS idx_site_cell_pci     ON t_site_cell(project_id, pci);
CREATE INDEX IF NOT EXISTS idx_site_cell_ci      ON t_site_cell(ci);

-- ---------------------------------------------------------------------
-- 11.4 t_cell_neighbor 工参邻区关系（与 t_site_cell 1:N）
--     同一小区下按 (neighbor_pci, neighbor_earfcn) 去重；整表替换时先删后插。
-- ---------------------------------------------------------------------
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
);

CREATE INDEX IF NOT EXISTS idx_cell_neighbor_cell ON t_cell_neighbor(site_cell_id);
CREATE INDEX IF NOT EXISTS idx_cell_neighbor_pci  ON t_cell_neighbor(neighbor_pci);

-- ---------------------------------------------------------------------
-- 11.5 t_geo_source 离线地理底图/坐标源（与工程 1:N）
--     source_kind 表示文件或坐标的原始坐标系，地图页统一转换到 WGS84 显示。
-- ---------------------------------------------------------------------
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
);

CREATE INDEX IF NOT EXISTS idx_geo_source_project ON t_geo_source(project_id);

-- ---------------------------------------------------------------------
-- 11.6 v_trace_session_summary 会话汇总（会话列表 / 导出直接取数）
-- ---------------------------------------------------------------------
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
GROUP BY s.session_id;

-- ---------------------------------------------------------------------
-- 11.7 v_site_cell_detail 工参 + 邻区数量（工参列表直接 JOIN）
-- ---------------------------------------------------------------------
CREATE VIEW IF NOT EXISTS v_site_cell_detail AS
SELECT
    c.*,
    COALESCE(n.neighbor_count, 0) AS neighbor_count
FROM t_site_cell c
LEFT JOIN (
    SELECT site_cell_id, COUNT(*) AS neighbor_count
      FROM t_cell_neighbor
     GROUP BY site_cell_id
) n ON n.site_cell_id = c.site_cell_id;


-- =====================================================================
-- 12. 室内扫图采样（schema v7 新增）
--
-- 现场需求：室内没有固定点位可测的区域，沿路线边走边采；样本只用于
-- 生成相对热力图，不生成伪点位、不写逐样本轨迹，也不参与点位统计。
--
-- 口径约定：
--   * 每一行必须带有效 GPS（经纬度 NOT NULL），否则采集服务不落库；
--   * 只写本表；t_sample_point / t_sample_trace / t_lte_serving_cell 均不增加行；
--   * 删除平面图或工程时级联删除扫图样本；
--   * 热力图按 map_id 读取本表，用图层配准矩阵把 GPS 换算成平面图归一化坐标。
-- =====================================================================

-- ---------------------------------------------------------------------
-- 12.1 t_heatmap_scan GPS 扫图样本（与平面图 1:N）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS t_heatmap_scan (
    scan_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id     INTEGER NOT NULL,
    map_id         INTEGER NOT NULL,
    sample_time    TEXT    NOT NULL,                                        -- 采样时刻
    source         TEXT    NOT NULL DEFAULT 'adb',                          -- 采集通道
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
    neighbors_json TEXT,                                                    -- 当次邻区快照（JSON）
    raw_json       TEXT,
    create_time    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (project_id) REFERENCES t_project(project_id)
        ON DELETE CASCADE ON UPDATE CASCADE,
    FOREIGN KEY (map_id) REFERENCES t_map_layer(map_id)
        ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_heatmap_scan_map_time
    ON t_heatmap_scan(map_id, sample_time);
CREATE INDEX IF NOT EXISTS idx_heatmap_scan_project_time
    ON t_heatmap_scan(project_id, sample_time);

