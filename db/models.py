"""数据库实体模型 + 业务枚举。

约定：枚举类字段在数据库里一律保存英文码（便于扩展、查询与多语言），
中文标签只在这里集中维护，界面与导出层通过 label_of() 取中文。
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any, ClassVar, Mapping

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# ---------------------------------------------------------------------------
# 枚举字典：code -> 中文标签（供 UI / 导出映射，不入库）
# ---------------------------------------------------------------------------
PROJECT_STATUS: dict[str, str] = {
    "draft": "草稿",
    "testing": "测试中",
    "paused": "暂停",
    "completed": "已完成",
    "archived": "已归档",
}

POINT_STATUS: dict[str, str] = {
    "pending": "待测",
    "testing": "测试中",
    "done": "已完成",
    "failed": "测试失败",
    "skipped": "已跳过",
}

POINT_TYPE: dict[str, str] = {
    "indoor": "室内分布",
    "outdoor": "室外宏站",
    "elevator": "电梯",
    "garage": "地下车库",
    "corridor": "楼道/走廊",
    "public": "公共区域",
    "other": "其他",
}

NETWORK_MODE: dict[str, str] = {
    "LTE": "LTE",
    "LTE-A": "LTE-A",
}

CALL_RESULT: dict[str, str] = {
    "connected": "接通",
    "no_answer": "未接通",
    "dropped": "掉话",
    "one_way": "单通",
}

# 人工听音质量 -> 中文标签（仅界面/服务层使用，不单独入库）
VOICE_QUALITY: dict[str, str] = {
    "clear": "清晰",
    "intermittent": "断续",
    "noisy": "杂音",
    "no_answer": "未接通",
    "dropped": "掉话",
}

# 质量码 -> (MOS, call_result)：t_voice_call_test 仍保存 MOS + 英文结果码
VOICE_QUALITY_PROFILE: dict[str, tuple[float, str]] = {
    "clear": (5.0, "connected"),
    "intermittent": (3.0, "connected"),
    "noisy": (2.0, "connected"),
    "no_answer": (1.0, "no_answer"),
    "dropped": (1.0, "dropped"),
}

EVENT_TYPE: dict[str, str] = {
    "weak_coverage": "弱覆盖",
    "pci_conflict": "PCI冲突",
    "handover_fail": "切换失败",
    "handover_success": "切换成功",
    "call_drop": "掉话",
    "interference": "干扰",
    "sinr_drop": "SINR骤降",
    "out_of_service": "脱网",
    "cell_reselection": "小区重选",
    "cross_zone": "越区",
    "other": "其他",
}

OPERATOR: dict[str, str] = {
    "cmcc": "中国移动",
    "cucc": "中国联通",
    "ctcc": "中国电信",
    "other": "其他",
}

# 仅用于界面/实时显示：数据库 t_project.operator 的 CHECK 仍只允许 cmcc/cucc/ctcc/other，
# 这里补上广电（cbnet）等展示标签，避免把 46015 显示成「其他」。
OPERATOR_DISPLAY: dict[str, str] = {
    **OPERATOR,
    "cbnet": "中国广电",
}


def operator_display_name(
    code: str | None,
    alpha: str | None = None,
    plmn: str | None = None,
    default: str = "—",
) -> str:
    """把运营商码 / 运营商名 / PLMN 统一成界面文字。

    English: display-only conversion. ``cbnet`` may be returned here but must
    be mapped back to ``other`` before writing ``t_project.operator``.

    * ``cbnet`` -> 中国广电（只显示，不写入工程表）；
    * 有 alpha 时优先用手机上报的名称（例如「中国广电」）；
    * 未知运营商保留 PLMN，显示 ``其他（46015）``，不再只写「其他」；
    * 全部缺失时返回 ``default``。
    """
    text = str(alpha or "").strip()
    key = str(code or "").strip()
    if key and key != "other":
        label = OPERATOR_DISPLAY.get(key)
        if label:
            return label
        if text:
            return text
        return key
    if text:
        return text
    digits = "".join(ch for ch in str(plmn or "") if ch.isdigit())
    if digits:
        return f"其他（{digits}）" if key == "other" else digits
    if key == "other":
        return OPERATOR_DISPLAY["other"]
    return default

# 地图图层（schema v2）：第一版只渲染 floor/site 两种位图，cad/geo 为预留取值
MAP_LAYER_KIND: dict[str, str] = {
    "floor": "楼层平面图",
    "site": "站点总图",
    "cad": "CAD 图纸",
    "geo": "地理底图",
}

# 源文件格式：dxf/dwg 只预留（导入时提示另存 PDF/PNG），pdf 由 GUI 渲染成 PNG 后入库
MAP_SOURCE_FORMAT: dict[str, str] = {
    "png": "PNG 图片",
    "jpeg": "JPEG 图片",
    "bmp": "BMP 图片",
    "tiff": "TIFF 图片",
    "pdf": "PDF 图纸",
    "dxf": "DXF 图纸",
    "dwg": "DWG 图纸",
    "wms": "在线地图",
}

MAP_STORAGE_KIND: dict[str, str] = {
    "blob": "内嵌",
    "file": "外链文件",
    "remote": "远程地址",
}

# GNSS 星座：Android GnssStatus 的 constellation type -> 英文码，界面/导出再映射中文
GNSS_CONSTELLATION: dict[str, str] = {
    "gps": "GPS",
    "sbas": "SBAS",
    "glonass": "GLONASS",
    "qzss": "QZSS",
    "beidou": "北斗",
    "galileo": "Galileo",
    "irnss": "IRNSS",
    "unknown": "未知",
}

# 点位四周照片的方向码（schema v4）：存英文码，界面/导出取中文
PHOTO_DIRECTION: dict[str, str] = {
    "east": "东",
    "south": "南",
    "west": "西",
    "north": "北",
}

# 测试会话状态（schema v5）
SESSION_STATUS: dict[str, str] = {
    "running": "进行中",
    "paused": "已暂停",
    "finished": "已完成",
    "aborted": "已中止",
}

# 会话/轨迹数据来源；wifi 为后续手机端自采补传预留，本轮只启用 adb
SESSION_TRANSPORT: dict[str, str] = {
    "adb": "ADB 采集",
    "wifi": "WiFi 补传",
    "manual": "手工导入",
}

TRACE_SOURCE: dict[str, str] = {
    "adb": "ADB 采集",
    "wifi": "WiFi 补传",
    "manual": "手工导入",
}

# 离线地理源坐标系；image 表示仅图片、不含地理配准
GEO_SOURCE_KIND: dict[str, str] = {
    "wgs84": "WGS84",
    "gcj02": "GCJ-02",
    "bd09": "BD-09",
    "image": "图片底图",
}

# MapService 第一版可直接接收的位图格式（TIFF 由 GUI 先转 PNG）
MAP_BINARY_FORMATS: frozenset[str] = frozenset({"png", "jpeg", "bmp"})

# 明确不支持的 CAD 格式（保留常量便于界面统一提示）
MAP_CAD_FORMATS: frozenset[str] = frozenset({"dxf", "dwg"})

# 工程状态机：只允许这些流转（service 层强校验）
PROJECT_STATUS_FLOW: dict[str, frozenset[str]] = {
    "draft": frozenset({"testing", "archived"}),
    "testing": frozenset({"paused", "completed", "archived"}),
    "paused": frozenset({"testing", "completed", "archived"}),
    "completed": frozenset({"testing", "archived"}),
    "archived": frozenset(),
}

BAND_OPTIONS: tuple[str, ...] = ("B1", "B3", "B5", "B8", "B34", "B38", "B39", "B40", "B41")
MODULATION_OPTIONS: tuple[str, ...] = ("QPSK", "16QAM", "64QAM", "256QAM")


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def now_text() -> str:
    """当前本地时间，统一入库格式。"""
    return datetime.now().strftime(TIME_FORMAT)


def label_of(mapping: Mapping[str, str], code: str | None, default: str = "") -> str:
    """英文码 -> 中文标签（界面/导出专用）。"""
    if code is None or code == "":
        return default
    return mapping.get(code, str(code))


def ensure_member(mapping: Mapping[str, str], code: Any, field_name: str, *, allow_none: bool = False) -> Any:
    """校验枚举取值，非法时抛 ValueError（中文提示可直接给界面）。"""
    if code is None:
        if allow_none:
            return None
        raise ValueError(f"{field_name} 不能为空，可选值：{', '.join(mapping)}")
    if code not in mapping:
        raise ValueError(f"{field_name} 取值非法：{code!r}，可选值：{', '.join(mapping)}")
    return code


def check_pci(value: Any, field_name: str = "pci") -> int | None:
    """PCI 物理小区标识：0~503。"""
    if value is None:
        return None
    try:
        pci = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是整数：{value!r}") from exc
    if not 0 <= pci <= 503:
        raise ValueError(f"{field_name} 必须在 0~503 之间：{pci}")
    return pci


def check_flag(value: Any, field_name: str) -> int | None:
    """布尔标记统一转 0/1。"""
    if value is None:
        return None
    if value in (0, 1, True, False):
        return 1 if value else 0
    raise ValueError(f"{field_name} 只能是 0/1：{value!r}")


def check_mos(value: Any, field_name: str = "call_quality") -> float | None:
    """MOS 评分：1.0~5.0。"""
    if value is None:
        return None
    try:
        mos = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是数字：{value!r}") from exc
    if not 1.0 <= mos <= 5.0:
        raise ValueError(f"{field_name} 必须在 1.0~5.0 之间：{mos}")
    return mos


class _RowModel:
    """dataclass 与 sqlite3.Row 之间的转换混入。"""

    id_field: ClassVar[str] = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]):
        names = {f.name for f in fields(cls)}  # type: ignore[arg-type]
        keys = row.keys() if hasattr(row, "keys") else row
        return cls(**{name: row[name] for name in keys if name in names})  # type: ignore[call-arg]

    def to_params(self, *, drop_none: bool = True) -> dict[str, Any]:
        data = {f.name: getattr(self, f.name) for f in fields(self)}  # type: ignore[arg-type]
        if drop_none:
            data = {k: v for k, v in data.items() if v is not None}
        return data

    @property
    def pk_value(self) -> Any:
        return getattr(self, self.id_field) if self.id_field else None


# ---------------------------------------------------------------------------
# 实体模型（字段顺序与 schema.sql 一致，全部可选，缺省由数据库默认值补齐）
# ---------------------------------------------------------------------------
@dataclass
class Project(_RowModel):
    """工程基础信息。"""

    id_field: ClassVar[str] = "project_id"
    project_id: int | None = None
    project_no: str | None = None
    survey_time: str | None = None
    site_name: str | None = None
    tester: str | None = None
    test_device: str | None = None
    operator: str | None = None
    test_spec: str | None = None
    create_time: str | None = None
    update_time: str | None = None
    status: str | None = None


@dataclass
class SamplePoint(_RowModel):
    """采样点。"""

    id_field: ClassVar[str] = "point_id"
    point_id: int | None = None
    project_id: int | None = None
    floor: str | None = None
    point_name: str | None = None
    point_type: str | None = None
    location_desc: str | None = None
    remark: str | None = None
    test_status: str | None = None


@dataclass
class ServingCell(_RowModel):
    """服务小区 4G 全量射频数据。"""

    id_field: ClassVar[str] = "record_id"
    record_id: int | None = None
    point_id: int | None = None
    sample_time: str | None = None
    network_mode: str | None = None
    mcc: int | None = None
    mnc: str | None = None
    enb_id: int | None = None
    ci: int | None = None
    pci: int | None = None
    tac: int | None = None
    earfcn_dl: int | None = None
    earfcn_ul: int | None = None
    band: str | None = None
    bandwidth: float | None = None
    rsrp: float | None = None
    rsrq: float | None = None
    sinr: float | None = None
    rssi: float | None = None
    tx_power: float | None = None
    ta: int | None = None
    mimo_rank: int | None = None
    dl_modulation: str | None = None
    ul_modulation: str | None = None
    prb_count: int | None = None
    mac_throughput: float | None = None
    bler: float | None = None
    sample_count: int | None = None
    raw_json: str | None = None


@dataclass
class NeighborCell(_RowModel):
    """邻小区 4G 测量数据。"""

    id_field: ClassVar[str] = "neighbor_id"
    neighbor_id: int | None = None
    point_id: int | None = None
    sample_time: str | None = None
    pci: int | None = None
    earfcn: int | None = None
    band: str | None = None
    rsrp: float | None = None
    rsrq: float | None = None
    priority: int | None = None
    is_same_freq: int | None = None
    is_handover_candidate: int | None = None
    raw_json: str | None = None


@dataclass
class PerformanceTest(_RowModel):
    """网络性能测试（与采样点 1:1）。"""

    id_field: ClassVar[str] = "perf_id"
    perf_id: int | None = None
    point_id: int | None = None
    ping_avg: float | None = None
    ping_loss: float | None = None
    upload_speed: float | None = None
    download_speed: float | None = None
    test_time: str | None = None


@dataclass
class VoiceCallTest(_RowModel):
    """语音通话拨测。"""

    id_field: ClassVar[str] = "call_id"
    call_id: int | None = None
    point_id: int | None = None
    call_index: int | None = None
    call_duration: float | None = None
    call_quality: float | None = None
    call_result: str | None = None
    test_time: str | None = None


@dataclass
class RfEvent(_RowModel):
    """射频异常事件。"""

    id_field: ClassVar[str] = "event_id"
    event_id: int | None = None
    project_id: int | None = None
    point_id: int | None = None
    event_time: str | None = None
    event_type: str | None = None
    event_detail: str | None = None
    before_pci: int | None = None
    after_pci: int | None = None
    rsrp_before: float | None = None
    sinr_before: float | None = None
    session_id: int | None = None


@dataclass
class MapLayer(_RowModel):
    """楼层平面图图层（t_map_layer）。"""

    id_field: ClassVar[str] = "map_id"
    map_id: int | None = None
    project_id: int | None = None
    floor: str | None = None
    layer_name: str | None = None
    layer_kind: str | None = None
    source_format: str | None = None
    storage_kind: str | None = None
    image_data: bytes | None = None
    file_path: str | None = None
    original_name: str | None = None
    source_page: int | None = None
    page_count: int | None = None
    image_width: int | None = None
    image_height: int | None = None
    byte_size: int | None = None
    sha256: str | None = None
    visible: int | None = None
    z_order: int | None = None
    opacity: float | None = None
    srid: int | None = None
    geo_bounds: str | None = None
    transform: str | None = None
    scale_factor: float | None = None
    scale_unit: str | None = None
    render_meta: str | None = None
    remark: str | None = None
    create_time: str | None = None
    update_time: str | None = None


@dataclass
class PointMarker(_RowModel):
    """图上的点位标记（t_point_marker），坐标归一化到 0~1。"""

    id_field: ClassVar[str] = "marker_id"
    marker_id: int | None = None
    map_id: int | None = None
    point_id: int | None = None
    x_norm: float | None = None
    y_norm: float | None = None
    note: str | None = None
    gps_anchor: int | None = None
    create_time: str | None = None
    update_time: str | None = None


@dataclass
class MapAnchor(_RowModel):
    """室内配准控制点快照（t_map_anchor）：局部 ENU + 经纬度 + 归一化坐标。"""

    id_field: ClassVar[str] = "anchor_id"
    anchor_id: int | None = None
    map_id: int | None = None
    anchor_name: str | None = None
    x_norm: float | None = None
    y_norm: float | None = None
    world_x: float | None = None
    world_y: float | None = None
    lon: float | None = None
    lat: float | None = None
    create_time: str | None = None


@dataclass
class GnssSample(_RowModel):
    """GNSS 定位结果（t_gnss_sample），拿不到定位时不写行。"""

    id_field: ClassVar[str] = "gnss_id"
    gnss_id: int | None = None
    point_id: int | None = None
    sample_time: str | None = None
    provider: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    altitude: float | None = None
    accuracy_h: float | None = None
    accuracy_v: float | None = None
    speed: float | None = None
    bearing: float | None = None
    satellite_count: int | None = None
    used_in_fix: int | None = None
    max_cn0: float | None = None
    mean_cn0: float | None = None
    fix_time: str | None = None
    age_s: float | None = None
    source: str | None = None
    raw_json: str | None = None


@dataclass
class GnssSatellite(_RowModel):
    """单颗 GNSS 卫星（t_gnss_satellite）。"""

    id_field: ClassVar[str] = "sat_id"
    sat_id: int | None = None
    gnss_id: int | None = None
    constellation: str | None = None
    svid: int | None = None
    cn0: float | None = None
    elevation: float | None = None
    azimuth: float | None = None
    used_in_fix: int | None = None
    raw_json: str | None = None


@dataclass
class PointPhoto(_RowModel):
    """点位四周照片（t_point_photo）：文件相对路径 + SHA-256，不含图片本体。"""

    id_field: ClassVar[str] = "photo_id"
    photo_id: int | None = None
    point_id: int | None = None
    seq: int | None = None
    direction: str | None = None
    heading: float | None = None
    in_range: int | None = None
    file_path: str | None = None
    file_name: str | None = None
    mime_type: str | None = None
    byte_size: int | None = None
    image_width: int | None = None
    image_height: int | None = None
    sha256: str | None = None
    captured_at: str | None = None
    compass_ok: int | None = None
    source: str | None = None
    raw_json: str | None = None


@dataclass
class TestSession(_RowModel):
    """测试会话（t_test_session）：一次连续测试的组织单元。"""

    id_field: ClassVar[str] = "session_id"
    session_id: int | None = None
    project_id: int | None = None
    session_name: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    status: str | None = None
    transport: str | None = None
    sample_count: int | None = None
    remark: str | None = None
    create_time: str | None = None
    update_time: str | None = None


@dataclass
class SampleTrace(_RowModel):
    """逐样本轨迹（t_sample_trace）：一次采样时点的扁平快照。"""

    id_field: ClassVar[str] = "trace_id"
    trace_id: int | None = None
    session_id: int | None = None
    project_id: int | None = None
    point_id: int | None = None
    sample_time: str | None = None
    source: str | None = None
    rsrp: float | None = None
    rsrq: float | None = None
    sinr: float | None = None
    rssi: float | None = None
    level: int | None = None
    pci: int | None = None
    ci: int | None = None
    enb_id: int | None = None
    tac: int | None = None
    earfcn: int | None = None
    band: str | None = None
    bandwidth: float | None = None
    latitude: float | None = None
    longitude: float | None = None
    altitude: float | None = None
    speed: float | None = None
    bearing: float | None = None
    accuracy_h: float | None = None
    accuracy_v: float | None = None
    neighbors_json: str | None = None
    events_json: str | None = None
    raw_json: str | None = None
    create_time: str | None = None


@dataclass
class HeatmapScan(_RowModel):
    """室内扫图采样（t_heatmap_scan）：GPS + 射频指标，仅用于热力图。"""

    id_field: ClassVar[str] = "scan_id"
    scan_id: int | None = None
    project_id: int | None = None
    map_id: int | None = None
    sample_time: str | None = None
    source: str | None = None
    rsrp: float | None = None
    rsrq: float | None = None
    sinr: float | None = None
    rssi: float | None = None
    level: int | None = None
    pci: int | None = None
    ci: int | None = None
    enb_id: int | None = None
    tac: int | None = None
    earfcn: int | None = None
    band: str | None = None
    bandwidth: float | None = None
    latitude: float | None = None
    longitude: float | None = None
    altitude: float | None = None
    speed: float | None = None
    bearing: float | None = None
    accuracy_h: float | None = None
    accuracy_v: float | None = None
    neighbors_json: str | None = None
    raw_json: str | None = None
    create_time: str | None = None


@dataclass
class SiteCell(_RowModel):
    """基站工参（t_site_cell）。"""

    id_field: ClassVar[str] = "site_cell_id"
    site_cell_id: int | None = None
    project_id: int | None = None
    site_name: str | None = None
    cell_name: str | None = None
    pci: int | None = None
    ci: int | None = None
    enb_id: int | None = None
    tac: int | None = None
    earfcn: int | None = None
    band: str | None = None
    bandwidth: float | None = None
    longitude: float | None = None
    latitude: float | None = None
    address: str | None = None
    remark: str | None = None
    create_time: str | None = None
    update_time: str | None = None


@dataclass
class CellNeighbor(_RowModel):
    """工参邻区关系（t_cell_neighbor）。"""

    id_field: ClassVar[str] = "neighbor_id"
    neighbor_id: int | None = None
    site_cell_id: int | None = None
    neighbor_pci: int | None = None
    neighbor_ci: int | None = None
    neighbor_earfcn: int | None = None
    neighbor_band: str | None = None
    rsrp: float | None = None
    remark: str | None = None
    create_time: str | None = None


@dataclass
class GeoSource(_RowModel):
    """离线地理底图 / 坐标源（t_geo_source）。"""

    id_field: ClassVar[str] = "geo_id"
    geo_id: int | None = None
    project_id: int | None = None
    source_name: str | None = None
    source_kind: str | None = None
    file_path: str | None = None
    url: str | None = None
    bounds_json: str | None = None
    transform_json: str | None = None
    remark: str | None = None
    create_time: str | None = None
    update_time: str | None = None


@dataclass(frozen=True)
class MarkerProgress:
    """某楼层的布点进度（界面底部提示用）。"""

    total: int = 0
    placed: int = 0

    @property
    def ratio(self) -> float:
        return self.placed / self.total if self.total else 0.0

    @property
    def pending(self) -> int:
        return max(self.total - self.placed, 0)

    def summary(self) -> str:
        if not self.total:
            return "该楼层还没有采样点"
        return f"已布点 {self.placed}/{self.total}"


def check_normalized(value: Any, field_name: str = "坐标") -> float:
    """归一化坐标校验：必须落在 0~1（含端点）。"""
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name}必须是数字：{value!r}") from exc
    if not 0.0 <= number <= 1.0:
        raise ValueError(f"{field_name}必须在 0~1 之间：{number}")
    return number


