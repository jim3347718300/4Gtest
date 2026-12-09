"""室内平面图 GPS 基点配准服务（schema v6）。

现场流程：
1. 在「采样点配置 → 地图布点」把靠窗点位摆到平面图上；
2. 勾选这些点位的「GPS 基点」（至少 3 个，推荐 4~6 个且方向分散）；
3. 点「重新计算室内配准」。

本服务把每个基点的历史 GPS 取中位数（优先 t_sample_trace，回退 v_point_gnss），
投影到局部 ENU，再用相似变换拟合到平面图像素。拟合完成后：

* ``t_map_layer.transform`` 保存矩阵/原点/质量，``scale_factor`` 保存米/像素；
* ``t_map_anchor`` 整体重写为本次使用的锚点快照；
* 任何锚点移动/删除、基点位开关变化或换底图都会让配准失效（由 MapService
  和本服务共同保证），避免用旧矩阵继续生成错误热力图。

English boundary: this service owns anchor collection, LSQ fitting, quality
grading and invalidation. GUI pages must not calculate or trust stale matrices
on their own.
"""

from __future__ import annotations

import itertools
import json
import math
import statistics
from dataclasses import dataclass
from typing import Any, Mapping

from db.dao.map_anchor_dao import MapAnchorDAO
from db.dao.map_layer_dao import MapLayerDAO
from db.dao.point_marker_dao import PointMarkerDAO
from db.dao.project_dao import ProjectDAO
from db.exceptions import RecordNotFoundError
from db.models import now_text
from services.indoor_geometry import (
    IndoorGeometryError,
    SimilarityTransform,
    fit_similarity,
    local_enu,
)

MIN_ANCHORS = 3
RECOMMENDED_ANCHORS = 6
MAX_OUTLIER_THRESHOLD_M = 30.0


class IndoorCalibrationError(ValueError):
    """室内配准业务错误（提示语可直接展示）。"""


@dataclass(frozen=True)
class AnchorCandidate:
    """一个「GPS 基点」候选（已带点位位置与 GPS 中位数）。"""

    point_id: int
    point_name: str
    floor: str
    x_norm: float
    y_norm: float
    lat: float | None
    lon: float | None
    gps_count: int = 0
    gps_source: str = ""
    latest_time: str = ""
    accuracy_m: float | None = None

    @property
    def usable(self) -> bool:
        return self.lat is not None and self.lon is not None

    @property
    def reason(self) -> str:
        if self.usable:
            return ""
        return "该点位还没有可用 GPS 采样（轨迹或点位定位）"


@dataclass(frozen=True)
class CalibrationReport:
    """配准状态 / 计算结果（页面可直接展示）。"""

    map_id: int
    configured: bool
    quality: str = ""
    anchor_total: int = 0
    usable_count: int = 0
    used_count: int = 0
    rejected_count: int = 0
    snapshot_count: int = 0
    rms_m: float | None = None
    max_residual_m: float | None = None
    scale_m_per_px: float | None = None
    rotation_deg: float | None = None
    computed_at: str = ""
    stale: bool = False
    skipped: tuple[str, ...] = ()
    message: str = ""

    @property
    def rank(self) -> str:
        """给页面着色用的简单等级：excellent/good/usable/low/none。"""
        return {
            "优秀": "excellent",
            "良好": "good",
            "可用": "usable",
            "偏低": "low",
            "不可用": "low",
        }.get(self.quality, "none" if not self.configured else "low")

    def summary(self) -> str:
        if not self.configured:
            return (
                self.message
                or "尚未配准：请在平面图上勾选至少 3 个靠窗 GPS 基点，再点「重新计算室内配准」"
            )
        parts = [
            f"配准{self.quality or '可用'}",
            f"{self.used_count}/{self.anchor_total} 个基点",
        ]
        if self.rms_m is not None:
            parts.append(f"RMS {self.rms_m:.1f} m")
        if self.scale_m_per_px is not None:
            parts.append(f"{self.scale_m_per_px:.3f} m/像素")
        if self.computed_at:
            parts.append(f"计算于 {self.computed_at}")
        if self.stale:
            parts.append("基点 GPS 有更新，建议重算")
        return " · ".join(parts)


class IndoorCalibrationService:
    """GPS 基点采集 + 相似变换拟合 + 快照/失效管理。"""

    def __init__(self, db) -> None:
        self.db = db
        self.layer_dao = MapLayerDAO(db)
        self.marker_dao = PointMarkerDAO(db)
        self.anchor_dao = MapAnchorDAO(db)
        self.project_dao = ProjectDAO(db)

    # ------------------------------------------------------------------
    # 查询：状态 / 候选锚点
    # ------------------------------------------------------------------
    def status(self, map_id: int) -> CalibrationReport:
        layer = self._require_layer(map_id)
        transform, quality, rms, max_residual, computed_at = self._load_transform(layer)
        candidates = self.anchor_candidates(int(map_id))
        snapshot_count = self.anchor_dao.count_by_map(int(map_id))
        stale = self._newer_gps_exists(int(map_id), computed_at) if transform else False
        if transform is None:
            return CalibrationReport(
                map_id=int(map_id),
                configured=False,
                anchor_total=len(candidates),
                usable_count=sum(1 for item in candidates if item.usable),
                snapshot_count=snapshot_count,
                message=(
                    "尚未配准：请勾选至少 3 个靠窗 GPS 基点"
                    "（推荐 4~6 个、分布在不同方向），再点「重新计算室内配准」"
                ),
            )
        used_count = 0
        try:
            payload = json.loads(str(layer["transform"]))
            if isinstance(payload, Mapping) and isinstance(payload.get("anchors"), list):
                used_count = len(payload["anchors"])
        except (TypeError, ValueError, json.JSONDecodeError):
            used_count = snapshot_count
        return CalibrationReport(
            map_id=int(map_id),
            configured=True,
            quality=quality,
            anchor_total=len(candidates),
            usable_count=sum(1 for item in candidates if item.usable),
            used_count=used_count or snapshot_count,
            snapshot_count=snapshot_count,
            rms_m=rms,
            max_residual_m=max_residual,
            scale_m_per_px=transform.scale_m_per_px,
            rotation_deg=transform.rotation_deg,
            computed_at=computed_at,
            stale=stale,
        )

    def anchor_candidates(self, map_id: int) -> list[AnchorCandidate]:
        """返回已勾选 GPS 基点的候选；每个点附带 GPS 中位数。"""
        layer = self._require_layer(map_id)
        rows = self.db.query_all(
            """
            SELECT m.marker_id, m.point_id, m.x_norm, m.y_norm,
                   p.point_name, p.floor
              FROM t_point_marker m
              JOIN t_sample_point p ON p.point_id = m.point_id
             WHERE m.map_id = ? AND m.gps_anchor = 1
             ORDER BY m.marker_id
            """,
            (int(map_id),),
        )
        candidates: list[AnchorCandidate] = []
        for row in rows:
            fix = self._gps_for_point(int(layer["project_id"]), int(row["point_id"]))
            candidates.append(
                AnchorCandidate(
                    point_id=int(row["point_id"]),
                    point_name=str(row["point_name"]),
                    floor=str(row["floor"]),
                    x_norm=float(row["x_norm"]),
                    y_norm=float(row["y_norm"]),
                    lat=None if fix is None else fix["lat"],
                    lon=None if fix is None else fix["lon"],
                    gps_count=0 if fix is None else int(fix["count"]),
                    gps_source="" if fix is None else str(fix["source"]),
                    latest_time="" if fix is None else str(fix["latest"]),
                    accuracy_m=None if fix is None else fix["accuracy"],
                )
            )
        return candidates

    # ------------------------------------------------------------------
    # 设置 / 取消基点
    # ------------------------------------------------------------------
    def set_anchor_flag(self, marker_id: int, enabled: bool) -> bool:
        """持久化「GPS 基点」勾选；锚点集合变化时让旧矩阵立即失效。"""
        marker = self.marker_dao.get(int(marker_id))
        if marker is None:
            raise RecordNotFoundError(f"点位标记不存在：marker_id={marker_id}")
        layer = self._require_layer(int(marker["map_id"]))
        self._require_editable_project(int(layer["project_id"]))
        current = bool(int(marker["gps_anchor"] or 0))
        target = bool(enabled)
        if current == target:
            return current
        with self.db.transaction():
            self.marker_dao.set_gps_anchor(int(marker_id), target)
            self._invalidate_layer(int(layer["map_id"]))
            self.project_dao.touch(int(layer["project_id"]))
        return target

    # ------------------------------------------------------------------
    # 计算 + 持久化
    # ------------------------------------------------------------------
    def calibrate(self, map_id: int) -> CalibrationReport:
        """重新计算配准并写回图层；失败抛 IndoorCalibrationError。"""
        layer = self._require_layer(map_id)
        self._require_editable_project(int(layer["project_id"]))
        width = int(layer["image_width"] or 0)
        height = int(layer["image_height"] or 0)
        if width <= 1 or height <= 1:
            raise IndoorCalibrationError("平面图像素尺寸无效，不能计算室内配准")

        candidates = self.anchor_candidates(int(map_id))
        usable = [item for item in candidates if item.usable]
        skipped = tuple(
            f"{item.point_name}：{item.reason}" for item in candidates if not item.usable
        )
        if len(usable) < MIN_ANCHORS:
            raise IndoorCalibrationError(
                f"可用 GPS 基点只有 {len(usable)} 个，至少需要 {MIN_ANCHORS} 个。"
                "请先确认这些点位的手机采样里有有效经纬度，或多勾选几个靠窗点位"
            )

        origin_lat = float(statistics.median(item.lat for item in usable if item.lat is not None))
        origin_lon = float(statistics.median(item.lon for item in usable if item.lon is not None))
        world = [
            local_enu(
                float(item.lat),
                float(item.lon),
                origin_lat=origin_lat,
                origin_lon=origin_lon,
            )
            for item in usable
        ]
        # 相似变换在“图片 y 向上”的坐标系里拟合；输出归一化坐标时再翻转 y。
        pixels = [
            (item.x_norm * (width - 1), (1.0 - item.y_norm) * (height - 1))
            for item in usable
        ]

        try:
            kept = list(range(len(usable)))
            rejected = 0
            # 至少 4 个基点时才做异常剔除；3 个点时任何剔除都会导致无解。
            if len(usable) >= 4:
                # 一个漂移点会把整体最小二乘带偏。先用三点子集（不受单点影响）
                # 找出中位残差最小的解，再据此标记 inlier，最后用 inlier 重算。
                best: tuple[float, Any, list[float]] | None = None
                for combo in itertools.combinations(range(len(usable)), MIN_ANCHORS):
                    try:
                        candidate = fit_similarity(
                            [world[index] for index in combo],
                            [pixels[index] for index in combo],
                        )
                    except IndoorGeometryError:
                        continue
                    residuals_m = [
                        (
                            math.hypot(
                                candidate.a * east - candidate.b * north + candidate.tx - u,
                                candidate.b * east + candidate.a * north + candidate.ty - v,
                            )
                            * candidate.scale_m_per_px
                        )
                        for (east, north), (u, v) in zip(world, pixels)
                    ]
                    score = float(statistics.median(residuals_m))
                    if best is None or score < best[0]:
                        best = (score, candidate, residuals_m)
                if best is None:
                    raise IndoorCalibrationError(
                        "GPS 基点分布退化（共线/重合），请重新选择至少 3 个不同方向的点位"
                    )
                _, solution, residuals_m = best
                median_m = float(statistics.median(residuals_m))
                threshold = max(MAX_OUTLIER_THRESHOLD_M, 3.0 * median_m)
                kept = [
                    index for index, residual in enumerate(residuals_m)
                    if residual <= threshold
                ]
                rejected = len(usable) - len(kept)
                if rejected and len(kept) < MIN_ANCHORS:
                    raise IndoorCalibrationError(
                        "GPS 基点残差差异过大，剔除异常后不足 3 个；"
                        "请检查是否选错点位或 GPS 定位漂移过大"
                    )
                solution = fit_similarity(
                    [world[index] for index in kept],
                    [pixels[index] for index in kept],
                )
            else:
                solution = fit_similarity(world, pixels)
        except IndoorGeometryError as exc:
            raise IndoorCalibrationError(str(exc)) from exc

        used = [usable[index] for index in kept]
        rms_m = float(solution.rms_px * solution.scale_m_per_px)
        max_residual_m = float(solution.max_residual_px * solution.scale_m_per_px)
        quality = self._quality_for(len(used), rms_m)
        if quality == "不可用":
            raise IndoorCalibrationError(
                f"配准误差过大（RMS {rms_m:.1f} m），请重新选择 GPS 基点；"
                "建议在靠窗、不同方向且相隔较远的位置选 4~6 个点"
            )

        transform = SimilarityTransform(
            a=solution.a,
            b=solution.b,
            tx=solution.tx,
            ty=solution.ty,
            origin_lat=origin_lat,
            origin_lon=origin_lon,
            image_width=width,
            image_height=height,
        )
        computed_at = now_text()
        payload = transform.to_payload()
        payload.update(
            {
                "anchor_count": len(candidates),
                "used_count": len(used),
                "rejected_count": int(rejected),
                "rms_m": rms_m,
                "max_residual_m": max_residual_m,
                "quality": quality,
                "computed_at": computed_at,
                "anchors": [
                    {
                        "point_id": item.point_id,
                        "point_name": item.point_name,
                        "x_norm": item.x_norm,
                        "y_norm": item.y_norm,
                        "lat": item.lat,
                        "lon": item.lon,
                        "gps_count": item.gps_count,
                        "source": item.gps_source,
                        "latest_time": item.latest_time,
                        "residual_m": solution.residuals_px[pos] * solution.scale_m_per_px,
                    }
                    for pos, item in enumerate(used)
                ],
            }
        )
        lons = [float(item.lon) for item in used if item.lon is not None]
        lats = [float(item.lat) for item in used if item.lat is not None]
        geo_bounds = (
            f"{min(lons):.8f},{min(lats):.8f},{max(lons):.8f},{max(lats):.8f}"
            if lons and lats
            else None
        )
        anchor_rows = [
            {
                "anchor_name": f"{item.point_id}:{item.point_name}",
                "x_norm": item.x_norm,
                "y_norm": item.y_norm,
                "world_x": world[index][0],
                "world_y": world[index][1],
                "lon": item.lon,
                "lat": item.lat,
            }
            for index, item in zip(kept, used)
        ]
        with self.db.transaction():
            self.layer_dao.set_georeference(
                int(map_id),
                srid=4326,
                geo_bounds=geo_bounds,
                transform=json.dumps(payload, ensure_ascii=False, sort_keys=True),
                scale_factor=transform.scale_m_per_px,
                scale_unit="m",
            )
            self.anchor_dao.replace_map(int(map_id), anchor_rows)
            self.project_dao.touch(int(layer["project_id"]))
        return CalibrationReport(
            map_id=int(map_id),
            configured=True,
            quality=quality,
            anchor_total=len(candidates),
            usable_count=len(usable),
            used_count=len(used),
            rejected_count=int(rejected),
            snapshot_count=len(anchor_rows),
            rms_m=rms_m,
            max_residual_m=max_residual_m,
            scale_m_per_px=transform.scale_m_per_px,
            rotation_deg=transform.rotation_deg,
            computed_at=computed_at,
            skipped=skipped,
        )

    def invalidate(self, map_id: int) -> None:
        layer = self._require_layer(map_id)
        self._require_editable_project(int(layer["project_id"]))
        with self.db.transaction():
            self._invalidate_layer(int(map_id))
            self.project_dao.touch(int(layer["project_id"]))

    # ------------------------------------------------------------------
    # 内部：GPS / 变换 / 失效
    # ------------------------------------------------------------------
    def _gps_for_point(self, project_id: int, point_id: int) -> dict[str, Any] | None:
        rows = self.db.query_all(
            """
            SELECT latitude, longitude, accuracy_h, sample_time
              FROM t_sample_trace
             WHERE project_id = ? AND point_id = ?
               AND latitude IS NOT NULL AND longitude IS NOT NULL
               AND ABS(latitude) > 1e-7 AND ABS(longitude) > 1e-7
             ORDER BY sample_time, trace_id
            """,
            (int(project_id), int(point_id)),
        )
        if rows:
            lats = [float(row["latitude"]) for row in rows]
            lons = [float(row["longitude"]) for row in rows]
            accuracies = [
                float(row["accuracy_h"]) for row in rows
                if row["accuracy_h"] is not None and float(row["accuracy_h"]) > 0
            ]
            return {
                "lat": float(statistics.median(lats)),
                "lon": float(statistics.median(lons)),
                "count": len(rows),
                "source": "轨迹中位数",
                "latest": str(rows[-1]["sample_time"] or ""),
                "accuracy": float(statistics.median(accuracies)) if accuracies else None,
            }
        latest = self.db.query_one(
            "SELECT gnss_latitude, gnss_longitude, gnss_sample_time, gnss_accuracy "
            "FROM v_point_gnss WHERE point_id = ?",
            (int(point_id),),
        )
        if latest is None:
            return None
        lat = latest["gnss_latitude"]
        lon = latest["gnss_longitude"]
        if lat is None or lon is None or abs(float(lat)) <= 1e-7 or abs(float(lon)) <= 1e-7:
            return None
        accuracy = latest["gnss_accuracy"]
        return {
            "lat": float(lat),
            "lon": float(lon),
            "count": 1,
            "source": "点位最新定位",
            "latest": str(latest["gnss_sample_time"] or ""),
            "accuracy": float(accuracy) if accuracy is not None and float(accuracy) > 0 else None,
        }

    @staticmethod
    def _quality_for(anchor_count: int, rms_m: float) -> str:
        if anchor_count >= 5 and rms_m <= 5.0:
            return "优秀"
        if anchor_count >= 4 and rms_m <= 10.0:
            return "良好"
        if anchor_count >= 3 and rms_m <= 20.0:
            return "可用"
        return "不可用"

    @staticmethod
    def _load_transform(
        layer: Any,
    ) -> tuple[SimilarityTransform | None, str, float | None, float | None, str]:
        text = layer["transform"]
        if not text:
            return None, "", None, None, ""
        try:
            payload = json.loads(str(text))
            if not isinstance(payload, Mapping):
                return None, "", None, None, ""
            transform = SimilarityTransform.from_payload(payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None, "", None, None, ""
        rms = payload.get("rms_m")
        max_residual = payload.get("max_residual_m")
        return (
            transform,
            str(payload.get("quality") or ""),
            None if rms is None else float(rms),
            None if max_residual is None else float(max_residual),
            str(payload.get("computed_at") or ""),
        )

    def _newer_gps_exists(self, map_id: int, computed_at: str) -> bool:
        if not computed_at:
            return False
        latest = self.db.query_scalar(
            """
            SELECT MAX(sample_time) FROM (
                SELECT MAX(t.sample_time) AS sample_time
                  FROM t_sample_trace t
                  JOIN t_point_marker m ON m.point_id = t.point_id
                 WHERE m.map_id = ? AND m.gps_anchor = 1
                   AND t.latitude IS NOT NULL AND t.longitude IS NOT NULL
                UNION ALL
                SELECT MAX(g.gnss_sample_time) AS sample_time
                  FROM v_point_gnss g
                  JOIN t_point_marker m ON m.point_id = g.point_id
                 WHERE m.map_id = ? AND m.gps_anchor = 1
                   AND g.gnss_latitude IS NOT NULL AND g.gnss_longitude IS NOT NULL
            )
            """,
            (int(map_id), int(map_id)),
        )
        return bool(latest and str(latest) > computed_at)

    def _invalidate_layer(self, map_id: int) -> None:
        self.layer_dao.clear_georeference(int(map_id))
        self.anchor_dao.delete_by_map(int(map_id))

    def _require_layer(self, map_id: int) -> Any:
        layer = self.layer_dao.get_meta(int(map_id))
        if layer is None:
            raise RecordNotFoundError(f"平面图不存在：map_id={map_id}")
        return layer

    def _require_editable_project(self, project_id: int) -> Any:
        project = self.project_dao.get(int(project_id))
        if project is None:
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")
        if str(project["status"]) in ("completed", "archived"):
            raise IndoorCalibrationError(
                "工程已完成或归档，不能调整室内配准（可在工程页重新开启测试）"
            )
        return project
