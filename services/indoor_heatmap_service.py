"""室内相对热力图服务（只读）。

输入：已配准平面图 + 当前工程的逐样本轨迹。
输出：按图层（总体/频段/小区/基站）聚合到点位，再插值成网格。

坐标优先级（与现场约定一致）：
    采样 GPS -> 局部 ENU -> 平面图归一化坐标；
    没有 GPS / 投影出图 -> 回退该点位的标记位置；
    两者都没有 -> 跳过该样本。

IDW 固定使用平方反比、96~128 网格和约 12% 对角线半径。
没有任何邻居的格子返回 ``None``，界面/导出保持透明，避免把“没测到”画成 0。

English boundary: this service is read-only. It never writes transform or
samples; callers must first run ``IndoorCalibrationService.calibrate``.
"""

from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from db.dao.heatmap_scan_dao import HeatmapScanDAO
from db.dao.map_layer_dao import MapLayerDAO
from db.dao.point_marker_dao import PointMarkerDAO
from db.exceptions import RecordNotFoundError
from services.indoor_geometry import IndoorGeometryError, SimilarityTransform

DEFAULT_GRID_SIZE = 96
MAX_GRID_SIZE = 128
DEFAULT_RADIUS_RATIO = 0.12
DEFAULT_POWER = 2.0
# 扫图样本可能上千条：按平面图长边最多 64 个空间格做中位数聚合，
# 把 IDW 的输入节点控制在数千以内，避免界面和导出被拖慢。
SCAN_BIN_EDGE = 64


class HeatmapError(ValueError):
    """热力图业务错误（提示语可直接展示）。"""


@dataclass(frozen=True)
class MetricSpec:
    key: str
    label: str
    unit: str
    min_value: float
    max_value: float
    stops: tuple[tuple[float, str], ...]


METRIC_SPECS: dict[str, MetricSpec] = {
    "rsrp": MetricSpec(
        "rsrp",
        "RSRP",
        "dBm",
        -120.0,
        -60.0,
        (
            (-120.0, "#7f1d1d"),
            (-110.0, "#dc2626"),
            (-100.0, "#f59e0b"),
            (-90.0, "#facc15"),
            (-80.0, "#22c55e"),
            (-60.0, "#15803d"),
        ),
    ),
    "sinr": MetricSpec(
        "sinr",
        "SINR",
        "dB",
        -10.0,
        30.0,
        (
            (-10.0, "#7f1d1d"),
            (0.0, "#dc2626"),
            (5.0, "#f59e0b"),
            (10.0, "#facc15"),
            (20.0, "#22c55e"),
            (30.0, "#15803d"),
        ),
    ),
    "rsrq": MetricSpec(
        "rsrq",
        "RSRQ",
        "dB",
        -20.0,
        0.0,
        (
            (-20.0, "#7f1d1d"),
            (-15.0, "#dc2626"),
            (-12.0, "#f59e0b"),
            (-9.0, "#facc15"),
            (-6.0, "#22c55e"),
            (0.0, "#15803d"),
        ),
    ),
}


@dataclass(frozen=True)
class HeatmapLayer:
    """一个可选图层（按频段 / PCI+CI+EARFCN / eNB 聚合）。"""

    key: str
    kind: str
    kind_label: str
    label: str
    detail: str
    sample_count: int = 0
    point_count: int = 0
    scan_count: int = 0


@dataclass(frozen=True)
class HeatmapNode:
    """聚合后的节点（热力图 IDW 的输入）：测试点位或扫图空间格。"""

    point_id: int | None
    point_name: str
    x_norm: float
    y_norm: float
    value: float
    sample_count: int
    source: str = "point"


@dataclass(frozen=True)
class HeatmapData:
    """一次热力图计算的完整结果（页面和导出共用）。"""

    project_id: int
    map_id: int
    floor: str
    layer_key: str
    layer_label: str
    metric: str
    metric_label: str
    unit: str
    display_min: float
    display_max: float
    value_min: float | None
    value_max: float | None
    image_width: int
    image_height: int
    grid_width: int
    grid_height: int
    grid: tuple[tuple[float | None, ...], ...]
    nodes: tuple[HeatmapNode, ...]
    sample_count: int
    point_count: int
    unmapped_count: int = 0
    offmap_count: int = 0
    skipped_count: int = 0
    point_sample_count: int = 0
    scan_sample_count: int = 0
    scan_node_count: int = 0
    scan_offmap_count: int = 0
    scan_skipped_count: int = 0
    calibration_quality: str = ""
    calibration_time: str = ""
    calibration_rms_m: float | None = None

    @property
    def node_count(self) -> int:
        return len(self.nodes)

    @property
    def covered_cells(self) -> int:
        return sum(
            1
            for row in self.grid
            for value in row
            if value is not None
        )

    def metadata_lines(self) -> tuple[str, ...]:
        range_text = "—"
        if self.value_min is not None and self.value_max is not None:
            range_text = (
                f"{self.value_min:.1f} ~ {self.value_max:.1f} {self.unit}"
            )
        calibration = self.calibration_quality or "未标注"
        if self.calibration_time:
            calibration += f"（{self.calibration_time}）"
        return (
            f"图层：{self.layer_label} · 指标：{self.metric_label}",
            f"聚合点位 {self.point_count} 个 / 有效样本 {self.sample_count} 条"
            f"（点位 {self.point_sample_count} · 扫图 {self.scan_sample_count}）"
            f" · 数值范围 {range_text}",
            f"室内配准：{calibration}",
            f"未定位回退 {self.unmapped_count} 条 · 点位出图 {self.offmap_count} 条"
            f" · 扫图出图 {self.scan_offmap_count} 条 / 跳过 {self.scan_skipped_count} 条",
        )


class IndoorHeatmapService:
    """按楼层平面图生成相对热力图（只读）。"""

    def __init__(self, db) -> None:
        self.db = db
        self.layer_dao = MapLayerDAO(db)
        self.marker_dao = PointMarkerDAO(db)
        self.scan_dao = HeatmapScanDAO(db)

    # ------------------------------------------------------------------
    # 图层发现
    # ------------------------------------------------------------------
    def list_layers(
        self,
        project_id: int,
        map_id: int,
        *,
        include_scan: bool = True,
    ) -> list[HeatmapLayer]:
        layer = self._require_layer(int(project_id), int(map_id))
        rows = self._load_rows(int(project_id), str(layer["floor"]))
        scan_rows = (
            self._load_scan_rows(int(project_id), int(map_id)) if include_scan else []
        )
        point_ids = {
            int(row["point_id"]) for row in rows if row["point_id"] is not None
        }
        result: list[HeatmapLayer] = [
            HeatmapLayer(
                key="all",
                kind="all",
                kind_label="总体",
                label="总体",
                detail=(
                    f"点位样本 {len(rows)} 条 / 扫图样本 {len(scan_rows)} 条"
                    if scan_rows
                    else f"全部样本 {len(rows)} 条"
                ),
                sample_count=len(rows) + len(scan_rows),
                point_count=len(point_ids),
                scan_count=len(scan_rows),
            )
        ]

        bands: dict[tuple[str, str], dict[str, Any]] = {}
        cells: dict[tuple[str, str, str], dict[str, Any]] = {}
        sites: dict[str, dict[str, Any]] = {}
        for row in rows:
            _add_layer_row(row, bands, cells, sites, scan=False)
        for row in scan_rows:
            _add_layer_row(row, bands, cells, sites, scan=True)

        for (band, earfcn), group in sorted(
            bands.items(), key=lambda item: (-int(item[1]["count"]), item[0])
        ):
            title = band or "未知频段"
            if earfcn:
                title += f" · EARFCN {earfcn}"
            result.append(
                HeatmapLayer(
                    key=f"band|{band}|{earfcn}",
                    kind="band",
                    kind_label="频段",
                    label=title,
                    detail=_layer_detail(group),
                    sample_count=int(group["count"]),
                    point_count=len(group["points"]),
                    scan_count=int(group.get("scans", 0)),
                )
            )
        for (pci, ci, earfcn), group in sorted(
            cells.items(), key=lambda item: (-int(item[1]["count"]), item[0])
        ):
            parts = []
            if pci:
                parts.append(f"PCI {pci}")
            if ci:
                parts.append(f"CI {ci}")
            if earfcn:
                parts.append(f"EARFCN {earfcn}")
            result.append(
                HeatmapLayer(
                    key=f"cell|{pci}|{ci}|{earfcn}",
                    kind="cell",
                    kind_label="小区",
                    label=" · ".join(parts) or "未知小区",
                    detail=_layer_detail(group),
                    sample_count=int(group["count"]),
                    point_count=len(group["points"]),
                    scan_count=int(group.get("scans", 0)),
                )
            )
        for enb, group in sorted(
            sites.items(), key=lambda item: (-int(item[1]["count"]), item[0])
        ):
            result.append(
                HeatmapLayer(
                    key=f"site|{enb}",
                    kind="site",
                    kind_label="基站",
                    label=f"eNB {enb}",
                    detail=_layer_detail(group),
                    sample_count=int(group["count"]),
                    point_count=len(group["points"]),
                    scan_count=int(group.get("scans", 0)),
                )
            )
        return result

    def layer_label(
        self,
        project_id: int,
        map_id: int,
        layer_key: str,
        *,
        include_scan: bool = True,
    ) -> str:
        for layer in self.list_layers(
            int(project_id), int(map_id), include_scan=include_scan
        ):
            if layer.key == layer_key:
                return layer.label
        return _label_from_key(layer_key)

    # ------------------------------------------------------------------
    # 热力图计算
    # ------------------------------------------------------------------
    def build_heatmap(
        self,
        project_id: int,
        map_id: int,
        layer_key: str = "all",
        metric: str = "rsrp",
        *,
        grid_size: int = DEFAULT_GRID_SIZE,
        radius_ratio: float = DEFAULT_RADIUS_RATIO,
        power: float = DEFAULT_POWER,
        include_scan: bool = True,
    ) -> HeatmapData:
        layer = self._require_layer(int(project_id), int(map_id))
        spec = METRIC_SPECS.get(str(metric))
        if spec is None:
            raise HeatmapError(f"不支持的指标：{metric}（可选 RSRP / SINR / RSRQ）")
        width = int(layer["image_width"] or 0)
        height = int(layer["image_height"] or 0)
        if width <= 1 or height <= 1:
            raise HeatmapError("平面图像素尺寸无效，不能生成热力图")
        transform = self._transform_for_layer(layer)
        markers = {
            int(row["point_id"]): row
            for row in self.marker_dao.list_by_map(int(map_id))
        }
        rows = self._load_rows(int(project_id), str(layer["floor"]))
        scan_rows = (
            self._load_scan_rows(int(project_id), int(map_id)) if include_scan else []
        )
        value_field = spec.key
        samples: dict[int, dict[str, Any]] = {}
        scan_samples: list[tuple[float, float, float]] = []
        unmapped = 0
        offmap = 0
        skipped = 0
        scan_offmap = 0
        scan_skipped = 0
        for row in rows:
            if not _matches_layer(row, layer_key):
                continue
            value = row[value_field]
            if value is None:
                skipped += 1
                continue
            point_id = row["point_id"]
            if point_id is None:
                skipped += 1
                continue
            marker = markers.get(int(point_id))
            position = self._row_position(row, transform, width, height, marker)
            if position is None:
                if row["latitude"] is not None and row["longitude"] is not None:
                    offmap += 1
                else:
                    unmapped += 1
                continue
            x_norm, y_norm, fallback = position
            if fallback:
                unmapped += 1
            group = samples.setdefault(
                int(point_id),
                {
                    "name": str(row["point_name"] or f"点位 #{point_id}"),
                    "values": [],
                    "xs": [],
                    "ys": [],
                },
            )
            group["values"].append(float(value))
            group["xs"].append(float(x_norm))
            group["ys"].append(float(y_norm))

        for row in scan_rows:
            if not _matches_layer(row, layer_key):
                continue
            value = row[value_field]
            if value is None:
                scan_skipped += 1
                continue
            latitude = row["latitude"]
            longitude = row["longitude"]
            if latitude is None or longitude is None:
                scan_skipped += 1
                continue
            try:
                x_norm, y_norm = transform.lonlat_to_normalized(
                    float(latitude), float(longitude)
                )
            except (IndoorGeometryError, TypeError, ValueError):
                scan_offmap += 1
                continue
            if not transform.contains_normalized(x_norm, y_norm, margin=0.0):
                scan_offmap += 1
                continue
            scan_samples.append((float(x_norm), float(y_norm), float(value)))

        scan_nodes = _bin_scan_nodes(scan_samples, SCAN_BIN_EDGE)
        nodes: list[HeatmapNode] = []
        for point_id, group in samples.items():
            values = group["values"]
            if not values:
                continue
            nodes.append(
                HeatmapNode(
                    point_id=int(point_id),
                    point_name=str(group["name"]),
                    x_norm=float(statistics.median(group["xs"])),
                    y_norm=float(statistics.median(group["ys"])),
                    value=float(statistics.median(values)),
                    sample_count=len(values),
                )
            )
        nodes.extend(scan_nodes)
        if not nodes:
            raise HeatmapError(
                "当前图层没有可定位的采样：请确认已跑过轨迹或扫图、"
                "点位已布到图上并完成室内配准"
            )
        nodes.sort(
            key=lambda item: (
                0 if item.source == "point" else 1,
                item.point_id if item.point_id is not None else 0,
                item.y_norm,
                item.x_norm,
            )
        )
        grid_width, grid_height = _grid_shape(width, height, grid_size)
        grid = _idw_grid(
            nodes,
            width,
            height,
            grid_width=grid_width,
            grid_height=grid_height,
            radius_ratio=float(radius_ratio),
            power=float(power),
        )
        quality, computed_at, rms_m = _transform_meta(layer)
        return HeatmapData(
            project_id=int(layer["project_id"]),
            map_id=int(map_id),
            floor=str(layer["floor"]),
            layer_key=str(layer_key),
            layer_label=_label_from_key(str(layer_key)),
            metric=spec.key,
            metric_label=spec.label,
            unit=spec.unit,
            display_min=spec.min_value,
            display_max=spec.max_value,
            value_min=min(node.value for node in nodes),
            value_max=max(node.value for node in nodes),
            image_width=width,
            image_height=height,
            grid_width=grid_width,
            grid_height=grid_height,
            grid=grid,
            nodes=tuple(nodes),
            sample_count=sum(node.sample_count for node in nodes),
            point_count=sum(1 for node in nodes if node.source == "point"),
            unmapped_count=unmapped,
            offmap_count=offmap,
            skipped_count=skipped,
            point_sample_count=sum(
                node.sample_count for node in nodes if node.source == "point"
            ),
            scan_sample_count=sum(node.sample_count for node in scan_nodes),
            scan_node_count=len(scan_nodes),
            scan_offmap_count=scan_offmap,
            scan_skipped_count=scan_skipped,
            calibration_quality=quality,
            calibration_time=computed_at,
            calibration_rms_m=rms_m,
        )

    # ------------------------------------------------------------------
    # 数据加载 / 坐标
    # ------------------------------------------------------------------
    def _load_rows(self, project_id: int, floor: str) -> list[Any]:
        return self.db.query_all(
            """
            SELECT t.trace_id, t.point_id, t.sample_time, t.rsrp, t.rsrq, t.sinr,
                   t.pci, t.ci, t.enb_id, t.earfcn, t.band,
                   t.latitude, t.longitude,
                   p.point_name, p.floor
              FROM t_sample_trace t
              JOIN t_sample_point p ON p.point_id = t.point_id
             WHERE t.project_id = ? AND p.floor = ?
             ORDER BY t.sample_time, t.trace_id
            """,
            (int(project_id), str(floor)),
        )

    def _load_scan_rows(self, project_id: int, map_id: int) -> list[Any]:
        """GPS 扫图样本：没有 point_id，只能走 GPS -> 配准矩阵定位。"""
        return self.db.query_all(
            """
            SELECT s.scan_id, NULL AS point_id, s.sample_time,
                   s.rsrp, s.rsrq, s.sinr, s.rssi, s.level,
                   s.pci, s.ci, s.enb_id, s.tac, s.earfcn, s.band, s.bandwidth,
                   s.latitude, s.longitude, s.accuracy_h,
                   '扫图' AS point_name
              FROM t_heatmap_scan s
              JOIN t_map_layer l ON l.map_id = s.map_id
             WHERE s.project_id = ? AND s.map_id = ?
             ORDER BY s.sample_time, s.scan_id
            """,
            (int(project_id), int(map_id)),
        )

    @staticmethod
    def _row_position(
        row: Any,
        transform: SimilarityTransform,
        width: int,
        height: int,
        marker: Any | None,
    ) -> tuple[float, float, bool] | None:
        """GPS 优先；出图或缺失时回退标记位置。返回 (x, y, 是否回退)。"""
        latitude = row["latitude"]
        longitude = row["longitude"]
        if latitude is not None and longitude is not None:
            try:
                x_norm, y_norm = transform.lonlat_to_normalized(
                    float(latitude), float(longitude)
                )
            except (IndoorGeometryError, TypeError, ValueError):
                x_norm = y_norm = -1.0
            if transform.contains_normalized(x_norm, y_norm, margin=0.0):
                return x_norm, y_norm, False
        if marker is not None:
            return float(marker["x_norm"]), float(marker["y_norm"]), True
        return None

    def _transform_for_layer(self, layer: Any) -> SimilarityTransform:
        text = layer["transform"]
        if not text:
            raise HeatmapError(
                "该楼层尚未完成室内配准：请先在地图布点页勾选 GPS 基点并计算配准"
            )
        try:
            payload = json.loads(str(text))
            if not isinstance(payload, Mapping):
                raise ValueError("transform 不是 JSON 对象")
            return SimilarityTransform.from_payload(payload)
        except (TypeError, ValueError, json.JSONDecodeError, IndoorGeometryError) as exc:
            raise HeatmapError(f"室内配准参数已损坏，请重新计算：{exc}") from exc

    def _require_layer(self, project_id: int, map_id: int) -> Any:
        layer = self.layer_dao.get_meta(int(map_id))
        if layer is None:
            raise RecordNotFoundError(f"平面图不存在：map_id={map_id}")
        if int(layer["project_id"]) != int(project_id):
            raise HeatmapError("平面图不属于当前工程")
        return layer


# ----------------------------------------------------------------------
# 图层过滤 / 网格 / 标签
# ----------------------------------------------------------------------
def _add_layer_row(
    row: Any,
    bands: dict[tuple[str, str], dict[str, Any]],
    cells: dict[tuple[str, str, str], dict[str, Any]],
    sites: dict[str, dict[str, Any]],
    *,
    scan: bool,
) -> None:
    """把一条点位/扫图样本累计到频段、小区、基站分组。"""
    point_id = row["point_id"]
    band = _component(row["band"])
    earfcn = _component(row["earfcn"])
    pci = _component(row["pci"])
    ci = _component(row["ci"])
    enb = _component(row["enb_id"])
    if band or earfcn:
        group = bands.setdefault(
            (band, earfcn),
            {"count": 0, "points": set(), "scans": 0, "earfcn": earfcn, "band": band},
        )
        group["count"] += 1
        if scan:
            group["scans"] += 1
        elif point_id is not None:
            group["points"].add(int(point_id))
    if pci or ci:
        group = cells.setdefault(
            (pci, ci, earfcn),
            {
                "count": 0,
                "points": set(),
                "scans": 0,
                "pci": pci,
                "ci": ci,
                "earfcn": earfcn,
            },
        )
        group["count"] += 1
        if scan:
            group["scans"] += 1
        elif point_id is not None:
            group["points"].add(int(point_id))
    if enb:
        group = sites.setdefault(enb, {"count": 0, "points": set(), "scans": 0})
        group["count"] += 1
        if scan:
            group["scans"] += 1
        elif point_id is not None:
            group["points"].add(int(point_id))


def _layer_detail(group: dict[str, Any]) -> str:
    count = int(group.get("count", 0) or 0)
    points = len(group.get("points", set()))
    scans = int(group.get("scans", 0) or 0)
    if scans:
        return f"{count} 条样本（点位 {points} · 扫图 {scans}）"
    return f"{count} 条样本 / {points} 个点位"


def _bin_scan_nodes(
    samples: Iterable[tuple[float, float, float]],
    max_edge: int = SCAN_BIN_EDGE,
) -> list[HeatmapNode]:
    """把扫图样本按空间格聚合成中位数节点，避免上千条样本拖慢 IDW。"""
    prepared = list(samples)
    if not prepared:
        return []
    edge = max(8, int(max_edge or SCAN_BIN_EDGE))
    xs = [item[0] for item in prepared]
    ys = [item[1] for item in prepared]
    span_x = max(xs) - min(xs)
    span_y = max(ys) - min(ys)
    if span_x >= span_y:
        columns = edge
        rows = max(1, min(edge, round(edge * span_y / span_x))) if span_x > 1e-9 else 1
    else:
        rows = edge
        columns = max(1, min(edge, round(edge * span_x / span_y))) if span_y > 1e-9 else 1
    buckets: dict[tuple[int, int], list[tuple[float, float, float]]] = {}
    for x_norm, y_norm, value in prepared:
        column = min(columns - 1, max(0, int(float(x_norm) * columns)))
        row = min(rows - 1, max(0, int(float(y_norm) * rows)))
        buckets.setdefault((row, column), []).append(
            (float(x_norm), float(y_norm), float(value))
        )
    result: list[HeatmapNode] = []
    for index, (_key, values) in enumerate(sorted(buckets.items())):
        result.append(
            HeatmapNode(
                point_id=None,
                point_name=f"扫图 {index + 1}",
                x_norm=float(statistics.median(item[0] for item in values)),
                y_norm=float(statistics.median(item[1] for item in values)),
                value=float(statistics.median(item[2] for item in values)),
                sample_count=len(values),
                source="scan",
            )
        )
    return result


def _component(value: Any) -> str:
    return "" if value is None else str(value)


def _matches_layer(row: Any, layer_key: str) -> bool:
    key = str(layer_key or "all")
    if key == "all":
        return True
    parts = key.split("|")
    if parts[0] == "band" and len(parts) == 3:
        return _component(row["band"]) == parts[1] and _component(row["earfcn"]) == parts[2]
    if parts[0] == "cell" and len(parts) == 4:
        return (
            _component(row["pci"]) == parts[1]
            and _component(row["ci"]) == parts[2]
            and _component(row["earfcn"]) == parts[3]
        )
    if parts[0] == "site" and len(parts) == 2:
        return _component(row["enb_id"]) == parts[1]
    return False


def _label_from_key(layer_key: str) -> str:
    key = str(layer_key or "all")
    if key == "all":
        return "总体"
    parts = key.split("|")
    if parts[0] == "band" and len(parts) == 3:
        title = parts[1] or "未知频段"
        return f"{title} · EARFCN {parts[2]}" if parts[2] else title
    if parts[0] == "cell" and len(parts) == 4:
        fields = []
        if parts[1]:
            fields.append(f"PCI {parts[1]}")
        if parts[2]:
            fields.append(f"CI {parts[2]}")
        if parts[3]:
            fields.append(f"EARFCN {parts[3]}")
        return " · ".join(fields) or "未知小区"
    if parts[0] == "site" and len(parts) == 2:
        return f"eNB {parts[1]}"
    return key


def _grid_shape(width: int, height: int, grid_size: int) -> tuple[int, int]:
    size = max(24, min(int(grid_size or DEFAULT_GRID_SIZE), MAX_GRID_SIZE))
    if width >= height:
        columns = size
        rows = max(24, round(size * height / width))
    else:
        rows = size
        columns = max(24, round(size * width / height))
    return int(columns), int(rows)


def _idw_grid(
    nodes: Iterable[HeatmapNode],
    width: int,
    height: int,
    *,
    grid_width: int,
    grid_height: int,
    radius_ratio: float,
    power: float,
) -> tuple[tuple[float | None, ...], ...]:
    """反距离加权插值；半径内没有点位时返回 None（透明）。"""
    prepared = list(nodes)
    ratio = max(0.02, min(float(radius_ratio), 0.5))
    radius = max(1.0, ratio * math.hypot(width, height))
    exponent = max(1.0, float(power))
    pixel_nodes = [
        (node.x_norm * (width - 1), node.y_norm * (height - 1), node.value)
        for node in prepared
    ]
    grid: list[tuple[float | None, ...]] = []
    for row_index in range(grid_height):
        y = (row_index + 0.5) / grid_height * (height - 1)
        values: list[float | None] = []
        for column_index in range(grid_width):
            x = (column_index + 0.5) / grid_width * (width - 1)
            weighted = 0.0
            weight_sum = 0.0
            for node_x, node_y, value in pixel_nodes:
                distance = math.hypot(node_x - x, node_y - y)
                if distance > radius:
                    continue
                if distance < 1e-6:
                    weighted = value
                    weight_sum = 1.0
                    break
                weight = 1.0 / (distance ** exponent)
                weighted += weight * value
                weight_sum += weight
            values.append(weighted / weight_sum if weight_sum > 0 else None)
        grid.append(tuple(values))
    return tuple(grid)


def _transform_meta(layer: Any) -> tuple[str, str, float | None]:
    text = layer["transform"]
    if not text:
        return "", "", None
    try:
        payload = json.loads(str(text))
        if not isinstance(payload, Mapping):
            return "", "", None
        rms = payload.get("rms_m")
        return (
            str(payload.get("quality") or ""),
            str(payload.get("computed_at") or ""),
            None if rms is None else float(rms),
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        return "", "", None
