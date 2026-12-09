"""室内扫图采样服务（schema v7）。

现场流程：先在「地图布点」完成 GPS 基点配准，再到「扫图采样」选择楼层平面图，
沿路线走动并定时采样。每次采样把 GPS 定位 + 当前服务小区射频指标写入
``t_heatmap_scan``，只用于室内热力图插值：

* 不创建 / 不关联 ``t_sample_point``，不是测试点位；
* 不写 ``t_sample_trace``、``t_lte_serving_cell``、``t_rf_event`` 等原始表；
* GPS 缺失、缓存过旧、坐标为 (0,0)、精度超限时不落库，并在返回结果里说明原因；
* 坐标换算仍使用平面图 ``transform``（与点位热力图同一套相似变换）。

English boundary: collection is intentionally isolated from point/session/export
semantics. The GUI calls :meth:`prepare`, :meth:`record_snapshot` (or
:meth:`capture`) and :meth:`stats`; SQL stays in the DAO.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from db.dao.heatmap_scan_dao import HeatmapScanDAO
from db.dao.map_layer_dao import MapLayerDAO
from db.dao.project_dao import ProjectDAO
from db.exceptions import RecordNotFoundError
from db.models import now_text
from services.indoor_geometry import IndoorGeometryError, SimilarityTransform
from services.monitor_service import LiveSnapshot, MonitorService

MAX_GNSS_AGE_S = 300.0
MIN_VALID_COORDINATE = 1e-7


class HeatmapScanError(ValueError):
    """扫图采样业务错误（提示语可直接展示）。"""


@dataclass(frozen=True)
class ScanTarget:
    """一次扫图采样的目标平面图（含已配准的坐标变换）。"""

    project_id: int
    map_id: int
    floor: str
    layer_name: str
    image_width: int
    image_height: int
    transform: SimilarityTransform
    quality: str = ""
    computed_at: str = ""

    def position(self, latitude: float, longitude: float) -> tuple[float, float] | None:
        """GPS -> 归一化坐标；不在图内返回 None（样本仍保留，热力图统计为出图）。"""
        try:
            x_norm, y_norm = self.transform.lonlat_to_normalized(
                float(latitude), float(longitude)
            )
        except (IndoorGeometryError, TypeError, ValueError):
            return None
        if not self.transform.contains_normalized(x_norm, y_norm, margin=0.0):
            return None
        return float(x_norm), float(y_norm)

    def summary(self) -> str:
        quality = self.quality or "已配准"
        text = f"{self.floor} · {self.layer_name} · {quality}"
        if self.computed_at:
            text += f"（{self.computed_at}）"
        return text


@dataclass(frozen=True)
class ScanRecordResult:
    """一次采样是否落库及原因。"""

    recorded: bool
    reason: str = ""
    scan_id: int | None = None
    sample_time: str = ""
    latitude: float | None = None
    longitude: float | None = None
    accuracy_h: float | None = None
    x_norm: float | None = None
    y_norm: float | None = None
    offmap: bool = False

    @property
    def on_map(self) -> bool:
        return self.x_norm is not None and self.y_norm is not None


@dataclass(frozen=True)
class ScanCapture:
    """一次「读设备 + 落库」的完整结果（界面显示快照和跳过原因）。"""

    snapshot: LiveSnapshot
    result: ScanRecordResult
    target: ScanTarget | None = None


@dataclass(frozen=True)
class ScanStats:
    """某张平面图的扫图汇总。"""

    project_id: int
    map_id: int
    sample_count: int = 0
    first_time: str = ""
    last_time: str = ""

    def summary(self) -> str:
        if not self.sample_count:
            return "尚未采集扫图样本"
        text = f"扫图样本 {self.sample_count} 条"
        if self.first_time:
            text += f" · {self.first_time[-8:]}"
        if self.last_time and self.last_time != self.first_time:
            text += f" ~ {self.last_time[-8:]}"
        return text


@dataclass(frozen=True)
class ScanPosition:
    """用于地图画轨迹的一条扫图样本（已换算为归一化坐标）。"""

    scan_id: int
    sample_time: str
    x_norm: float
    y_norm: float
    rsrp: float | None = None
    sinr: float | None = None
    rsrq: float | None = None
    offmap: bool = False


class HeatmapScanService:
    """GPS 扫图采样：落库、坐标换算、统计与清理。"""

    def __init__(self, db) -> None:
        self.db = db
        self.scan_dao = HeatmapScanDAO(db)
        self.layer_dao = MapLayerDAO(db)
        self.project_dao = ProjectDAO(db)

    # ------------------------------------------------------------------
    # 目标平面图 / 配准
    # ------------------------------------------------------------------
    def prepare(self, project_id: int, map_id: int) -> ScanTarget:
        """开始扫图前的校验：工程可测、平面图属于该工程且已配准。"""
        target = self._load_target(int(project_id), int(map_id))
        self._require_editable_project(int(project_id))
        return target

    def target(self, project_id: int, map_id: int) -> ScanTarget:
        """只读取平面图/配准信息（查看历史样本、绘制轨迹时使用）。"""
        return self._load_target(int(project_id), int(map_id))

    def _require_map(self, project_id: int, map_id: int) -> Any:
        layer = self.layer_dao.get_meta(int(map_id))
        if layer is None:
            raise RecordNotFoundError(f"平面图不存在：map_id={map_id}")
        if int(layer["project_id"]) != int(project_id):
            raise HeatmapScanError("平面图不属于当前工程")
        return layer

    def _load_target(self, project_id: int, map_id: int) -> ScanTarget:
        layer = self._require_map(int(project_id), int(map_id))
        width = int(layer["image_width"] or 0)
        height = int(layer["image_height"] or 0)
        if width <= 1 or height <= 1:
            raise HeatmapScanError("平面图像素尺寸无效，不能用于扫图采样")
        text = layer["transform"]
        if not text:
            raise HeatmapScanError(
                "该楼层尚未完成室内配准：请先在「地图布点」勾选 GPS 基点并计算配准，再开始扫图"
            )
        try:
            payload = json.loads(str(text))
            if not isinstance(payload, dict):
                raise ValueError("transform 不是 JSON 对象")
            transform = SimilarityTransform.from_payload(payload)
        except (TypeError, ValueError, json.JSONDecodeError, IndoorGeometryError) as exc:
            raise HeatmapScanError(f"室内配准参数已损坏，请重新计算：{exc}") from exc
        return ScanTarget(
            project_id=int(project_id),
            map_id=int(map_id),
            floor=str(layer["floor"]),
            layer_name=str(layer["layer_name"]),
            image_width=width,
            image_height=height,
            transform=transform,
            quality=str(payload.get("quality") or ""),
            computed_at=str(payload.get("computed_at") or ""),
        )

    # ------------------------------------------------------------------
    # 采样 / 落库
    # ------------------------------------------------------------------
    def capture(
        self,
        monitor_service: MonitorService,
        target: ScanTarget,
        *,
        serial: str | None = None,
        max_accuracy_m: float = 0.0,
    ) -> ScanCapture:
        """读一次实时快照并尝试落库；``persist=False`` 确保不写事件/轨迹。"""
        snapshot = monitor_service.sample(
            serial,
            project_id=target.project_id,
            point_id=None,
            persist=False,
        )
        result = self.record_snapshot(
            snapshot, target, max_accuracy_m=max_accuracy_m
        )
        return ScanCapture(snapshot=snapshot, result=result, target=target)

    def record_snapshot(
        self,
        snapshot: LiveSnapshot,
        target: ScanTarget,
        *,
        max_accuracy_m: float = 0.0,
    ) -> ScanRecordResult:
        """按 GPS/指标门控写一行扫图样本；不满足条件时返回 recorded=False。"""
        sample_time = str(snapshot.captured_at or now_text())
        gnss = snapshot.gnss
        if gnss is None:
            return ScanRecordResult(False, "未采集到定位（等待 GPS 定位）", sample_time=sample_time)
        if not gnss.has_fix:
            reason = gnss.error or "GPS 尚未定位"
            return ScanRecordResult(False, f"GPS 无有效坐标：{reason}", sample_time=sample_time)
        latitude = float(gnss.latitude)  # type: ignore[arg-type]
        longitude = float(gnss.longitude)  # type: ignore[arg-type]
        if (
            abs(latitude) <= MIN_VALID_COORDINATE
            and abs(longitude) <= MIN_VALID_COORDINATE
        ):
            return ScanRecordResult(False, "GPS 坐标为 (0,0)，请等待真实定位", sample_time=sample_time)
        if gnss.age_s is not None and float(gnss.age_s) > MAX_GNSS_AGE_S:
            return ScanRecordResult(
                False,
                f"GPS 缓存过旧（{float(gnss.age_s):.0f} s > {MAX_GNSS_AGE_S:.0f} s）",
                sample_time=sample_time,
            )
        threshold = float(max_accuracy_m or 0.0)
        accuracy = None if gnss.accuracy_h is None else float(gnss.accuracy_h)
        if threshold > 0:
            if accuracy is None:
                return ScanRecordResult(
                    False, "未提供水平精度，无法按精度阈值筛选", sample_time=sample_time
                )
            if accuracy > threshold:
                return ScanRecordResult(
                    False,
                    f"GPS 精度不足（{accuracy:.1f} m > {threshold:.1f} m）",
                    sample_time=sample_time,
                )
        if all(value is None for value in (snapshot.rsrp, snapshot.sinr, snapshot.rsrq)):
            return ScanRecordResult(
                False, "没有可用射频指标（RSRP/SINR/RSRQ 均为空）", sample_time=sample_time
            )

        position = target.position(latitude, longitude)
        data = {
            "project_id": target.project_id,
            "map_id": target.map_id,
            "sample_time": sample_time,
            "source": "adb",
            "rsrp": snapshot.rsrp,
            "rsrq": snapshot.rsrq,
            "sinr": snapshot.sinr,
            "rssi": snapshot.rssi,
            "level": snapshot.level,
            "pci": snapshot.pci,
            "ci": snapshot.ci,
            "enb_id": snapshot.enb_id,
            "tac": snapshot.tac,
            "earfcn": snapshot.earfcn,
            "band": snapshot.band,
            "bandwidth": snapshot.bandwidth,
            "latitude": latitude,
            "longitude": longitude,
            "altitude": gnss.altitude,
            "speed": gnss.speed,
            "bearing": gnss.bearing,
            "accuracy_h": accuracy,
            "accuracy_v": gnss.accuracy_v,
            "neighbors_json": _neighbors_json(snapshot),
            "raw_json": _raw_json(snapshot, gnss, position),
        }
        with self.db.transaction():
            scan_id = self.scan_dao.insert(data)
        reason = "已记录"
        if position is None:
            reason = "已记录（GPS 不在平面图范围内，热力图将统计为出图）"
        return ScanRecordResult(
            True,
            reason,
            scan_id=int(scan_id),
            sample_time=sample_time,
            latitude=latitude,
            longitude=longitude,
            accuracy_h=accuracy,
            x_norm=None if position is None else float(position[0]),
            y_norm=None if position is None else float(position[1]),
            offmap=position is None,
        )

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def stats(self, project_id: int, map_id: int) -> ScanStats:
        first_time, last_time = self.scan_dao.time_range(int(project_id), int(map_id))
        return ScanStats(
            project_id=int(project_id),
            map_id=int(map_id),
            sample_count=self.scan_dao.count_by_map(int(project_id), int(map_id)),
            first_time=first_time,
            last_time=last_time,
        )

    def recent(
        self, project_id: int, map_id: int, limit: int = 50
    ) -> list[Any]:
        return self.scan_dao.list_recent(int(project_id), int(map_id), limit=limit)

    def rows(self, project_id: int, map_id: int) -> list[Any]:
        """按时间升序返回整张图的扫图样本（热力图服务使用）。"""
        return self.scan_dao.list_by_map(int(project_id), int(map_id))

    def positions(
        self,
        project_id: int,
        map_id: int,
        *,
        limit: int | None = None,
    ) -> list[ScanPosition]:
        """把扫图样本换算成归一化坐标，供画轨迹；出图样本保留 offmap 标记。"""
        target = self._load_target(int(project_id), int(map_id))
        rows = self.scan_dao.list_by_map(int(project_id), int(map_id))
        if limit is not None and int(limit) > 0:
            rows = rows[-int(limit):]
        result: list[ScanPosition] = []
        for row in rows:
            position = target.position(float(row["latitude"]), float(row["longitude"]))
            result.append(
                ScanPosition(
                    scan_id=int(row["scan_id"]),
                    sample_time=str(row["sample_time"] or ""),
                    x_norm=0.0 if position is None else float(position[0]),
                    y_norm=0.0 if position is None else float(position[1]),
                    rsrp=_as_float(row["rsrp"]),
                    sinr=_as_float(row["sinr"]),
                    rsrq=_as_float(row["rsrq"]),
                    offmap=position is None,
                )
            )
        return result

    def clear_map(self, project_id: int, map_id: int) -> int:
        """清空某张平面图的扫图样本（不删除点位、轨迹或事件）。"""
        self._require_editable_project(int(project_id))
        # 配准失效后仍允许清理历史扫图样本；这里只校验平面图归属。
        self._require_map(int(project_id), int(map_id))
        with self.db.transaction():
            deleted = self.scan_dao.delete_by_map(int(project_id), int(map_id))
            if deleted:
                self.project_dao.touch(int(project_id))
        return int(deleted)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _require_editable_project(self, project_id: int) -> Any:
        project = self.project_dao.get(int(project_id))
        if project is None:
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")
        if str(project["status"]) in ("completed", "archived"):
            raise HeatmapScanError(
                "工程已完成或归档，不能继续扫图（可在工程页重新开启测试）"
            )
        return project


# ---------------------------------------------------------------------------
# JSON 快照 / 数值工具
# ---------------------------------------------------------------------------
def _as_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _neighbors_json(snapshot: LiveSnapshot) -> str | None:
    if not snapshot.neighbors:
        return None
    payload = [
        {
            "pci": item.pci,
            "earfcn": item.earfcn,
            "band": item.band,
            "rsrp": item.rsrp,
            "rsrq": item.rsrq,
            "rssi": item.rssi,
        }
        for item in snapshot.neighbors
    ]
    return json.dumps(payload, ensure_ascii=False)


def _raw_json(
    snapshot: LiveSnapshot,
    gnss: Any,
    position: tuple[float, float] | None,
) -> str:
    payload = {
        "captured_at": snapshot.captured_at,
        "serial": snapshot.serial,
        "identity_source": snapshot.identity_source,
        "operator": snapshot.operator_code,
        "plmn": snapshot.plmn,
        "gnss": {
            "source": gnss.source,
            "provider": gnss.provider,
            "age_s": gnss.age_s,
            "satellite_count": gnss.satellite_count,
            "used_in_fix": gnss.used_in_fix,
            "mean_cn0": gnss.mean_cn0,
            "max_cn0": gnss.max_cn0,
        },
        "position": (
            None
            if position is None
            else {"x_norm": position[0], "y_norm": position[1]}
        ),
    }
    return json.dumps(payload, ensure_ascii=False)
