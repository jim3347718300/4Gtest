"""离线地理源与轨迹上图服务（schema v5）。

``t_geo_source`` 只登记底图元数据；轨迹点统一先转换到 WGS84，
再按地理范围归一化到 0~1，供地图控件叠加在图片上：

    * source_kind=wgs84/gcj02/bd09 时，bounds 也按同一坐标系解释；
    * source_kind=image 表示纯图片底图，bounds 直接按 WGS84 使用；
    * 没有 bounds 时按轨迹点自适应（留 5% 边距），绝不伪造 0,0。

English projection contract:
    ``ProjectedTrace.points`` are normalized to 0..1 with the Y axis pointing
    down, matching Qt widget coordinates. Keep raw WGS84 values out of widgets;
    convert through this service so image/geo layers share one convention.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from collector.config import ROOT_DIR
from db.dao.geo_source_dao import GeoSourceDAO
from db.database import DatabaseManager
from db.exceptions import RecordNotFoundError
from db.models import GEO_SOURCE_KIND, ensure_member
from services.coords import apply_offset
from services.project_service import ProjectService

_BOUND_KEYS = ("min_lat", "min_lon", "max_lat", "max_lon")
_PADDING_RATIO = 0.05


@dataclass
class ProjectedTrace:
    """轨迹点 + 底图范围（归一化坐标 0~1，y 轴向下）。

    ``skipped`` counts rows rejected by coordinate conversion/bounds checks;
    the UI uses it to show a data-quality hint instead of silently dropping
    points.
    """

    points: list[dict[str, Any]] = field(default_factory=list)
    bounds: dict[str, float] | None = None
    skipped: int = 0


class GeoSourceService:
    """离线地理源 CRUD + 轨迹投影。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.project_service = ProjectService(db)
        self.geo_dao = GeoSourceDAO(db)

    # ------------------------------------------------------------------
    # 地理源 CRUD
    # ------------------------------------------------------------------
    def list_sources(self, project_id: int) -> list[Any]:
        return self.geo_dao.list_by_project(int(project_id))

    def get_source(self, geo_id: int) -> Any | None:
        return self.geo_dao.get(int(geo_id))

    def require_source(self, geo_id: int) -> Any:
        row = self.geo_dao.get(int(geo_id))
        if row is None:
            raise RecordNotFoundError(f"地理源不存在：geo_id={geo_id}")
        return row

    def save_source(
        self,
        project_id: int,
        data: Mapping[str, Any],
        *,
        geo_id: int | None = None,
    ) -> int:
        """新增/更新地理源；同名底图走 UPSERT。"""
        project = self.project_service.require_project(int(project_id))
        name = str(data.get("source_name") or "").strip()
        if not name:
            raise ValueError("地理源名称不能为空")
        # English: source_kind controls both image lookup and bounds semantics.
        # Keep it validated here; GUI code only passes the selected combo value.
        kind = ensure_member(GEO_SOURCE_KIND, data.get("source_kind") or "wgs84", "source_kind")
        file_path = str(data.get("file_path") or "").strip() or None
        url = str(data.get("url") or "").strip() or None
        if kind == "image" and not file_path and not url:
            raise ValueError("图片底图必须填写本地文件或 URL")
        bounds = self.parse_bounds(data.get("bounds"))
        fields: dict[str, Any] = {
            "project_id": int(project["project_id"]),
            "source_name": name,
            "source_kind": kind,
            "file_path": file_path,
            "url": url,
            "bounds_json": self.format_bounds(bounds) if bounds else None,
            "transform_json": _json_text(data.get("transform")) if data.get("transform") else None,
            "remark": str(data.get("remark") or "").strip() or None,
        }
        if geo_id is None:
            with self.db.transaction():
                self.geo_dao.upsert_source(fields)
            row = self.geo_dao.get_by_name(int(project["project_id"]), name)
            if row is None:  # pragma: no cover - UPSERT 后不应发生
                raise RecordNotFoundError("地理源保存后未能读取")
            return int(row["geo_id"])
        row = self.require_source(geo_id)
        if int(row["project_id"]) != int(project["project_id"]):
            raise ValueError(
                f"地理源 {geo_id} 属于工程 {row['project_id']}，与当前工程不一致"
            )
        with self.db.transaction():
            self.geo_dao.update(int(geo_id), **fields)
        return int(geo_id)

    def delete_source(self, geo_id: int) -> int:
        self.require_source(geo_id)
        return self.geo_dao.delete(int(geo_id))
    # ------------------------------------------------------------------
    # 范围 / 文件
    # ------------------------------------------------------------------
    @staticmethod
    def parse_bounds(value: Any) -> dict[str, float] | None:
        """接受 JSON 对象、逗号分隔四个数，或 ``None``。

        English: bounds are always stored in the source coordinate system, not
        WGS84, except for ``source_kind=image`` where they are treated as WGS84.
        """
        if value is None or value == "":
            return None
        data: Any = value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.startswith("{"):
                try:
                    data = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"bounds JSON 格式错误：{exc}") from exc
            else:
                parts = [part for part in text.replace("，", ",").split(",") if part.strip()]
                if len(parts) != 4:
                    raise ValueError("bounds 需要 4 个数字：min_lat,min_lon,max_lat,max_lon")
                try:
                    data = dict(zip(_BOUND_KEYS, (float(part) for part in parts)))
                except ValueError as exc:
                    raise ValueError(f"bounds 必须是数字：{text}") from exc
        if not isinstance(data, Mapping):
            raise ValueError("bounds 必须是对象或四个数字")
        try:
            bounds = {key: float(data[key]) for key in _BOUND_KEYS}
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"bounds 缺少字段：{', '.join(_BOUND_KEYS)}") from exc
        if not -90 <= bounds["min_lat"] < bounds["max_lat"] <= 90:
            raise ValueError("bounds 纬度范围非法")
        if not -180 <= bounds["min_lon"] < bounds["max_lon"] <= 180:
            raise ValueError("bounds 经度范围非法")
        return bounds

    @staticmethod
    def format_bounds(bounds: Mapping[str, float] | None) -> str | None:
        if not bounds:
            return None
        return _json_text({key: float(bounds[key]) for key in _BOUND_KEYS})

    @staticmethod
    def source_image_path(row: Any) -> Path | None:
        """把库里的 file_path 解析成绝对路径（相对路径按软件目录）。"""
        file_path = str(row["file_path"] or "").strip()
        if not file_path:
            return None
        path = Path(file_path).expanduser()
        return path if path.is_absolute() else ROOT_DIR / path

    # ------------------------------------------------------------------
    # 轨迹读取 / 投影
    # ------------------------------------------------------------------
    def trace_rows(
        self,
        project_id: int,
        *,
        session_id: int | None = None,
        limit: int = 5000,
    ) -> list[Any]:
        sql = [
            "SELECT t.*, p.floor AS point_floor, p.point_name AS point_name "
            "FROM t_sample_trace t "
            "LEFT JOIN t_sample_point p ON p.point_id = t.point_id "
            "WHERE t.project_id = :pid AND t.latitude IS NOT NULL AND t.longitude IS NOT NULL"
        ]
        params: dict[str, Any] = {"pid": int(project_id), "limit": int(limit)}
        if session_id is not None:
            sql.append(" AND t.session_id = :sid")
            params["sid"] = int(session_id)
        sql.append(" ORDER BY t.sample_time, t.trace_id LIMIT :limit")
        return self.db.query_all("".join(sql), params)

    def project_points(
        self,
        rows: Iterable[Any],
        source_kind: str | None,
        bounds: Mapping[str, float] | None = None,
    ) -> ProjectedTrace:
        """轨迹（WGS84）-> 图片归一化坐标。"""
        kind = (source_kind or "wgs84").strip().lower()
        if kind not in GEO_SOURCE_KIND:
            kind = "wgs84"
        coordinate_kind = "wgs84" if kind == "image" else kind
        raw: list[tuple[Any, float, float, float | None]] = []
        for row in rows:
            converted = apply_offset(row["latitude"], row["longitude"], "wgs84")
            if converted is None:
                continue
            rsrp = None if row["rsrp"] is None else float(row["rsrp"])
            raw.append((row, converted[0], converted[1], rsrp))
        if not raw:
            return ProjectedTrace(points=[], bounds=None, skipped=0)

        active_bounds = self._source_bounds(bounds, coordinate_kind) or self._auto_bounds(
            [(item[1], item[2], item[3]) for item in raw]
        )
        if active_bounds is None:
            return ProjectedTrace(points=[], bounds=None, skipped=len(raw))
        lat_span = max(active_bounds["max_lat"] - active_bounds["min_lat"], 1e-9)
        lon_span = max(active_bounds["max_lon"] - active_bounds["min_lon"], 1e-9)
        points: list[dict[str, Any]] = []
        skipped = 0
        for row, lat, lon, rsrp in raw:
            x = (lon - active_bounds["min_lon"]) / lon_span
            y = (active_bounds["max_lat"] - lat) / lat_span
            if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
                skipped += 1
                continue
            label = " ".join(
                part
                for part in (
                    str(row["point_floor"] or ""),
                    str(row["point_name"] or ""),
                )
                if part
            )
            points.append(
                {
                    "trace_id": int(row["trace_id"]),
                    "session_id": int(row["session_id"]),
                    "point_id": row["point_id"],
                    "sample_time": str(row["sample_time"] or ""),
                    "rsrp": rsrp,
                    "latitude": lat,
                    "longitude": lon,
                    "x_norm": x,
                    "y_norm": y,
                    "point_label": label or "—",
                }
            )
        return ProjectedTrace(points=points, bounds=active_bounds, skipped=skipped)

    @staticmethod
    def _source_bounds(
        bounds: Mapping[str, float] | None,
        coordinate_kind: str,
    ) -> dict[str, float] | None:
        if not bounds:
            return None
        low = apply_offset(bounds["min_lat"], bounds["min_lon"], coordinate_kind)
        high = apply_offset(bounds["max_lat"], bounds["max_lon"], coordinate_kind)
        if low is None or high is None:
            return None
        return {
            "min_lat": min(low[0], high[0]),
            "max_lat": max(low[0], high[0]),
            "min_lon": min(low[1], high[1]),
            "max_lon": max(low[1], high[1]),
        }

    @staticmethod
    def _auto_bounds(values: Iterable[Sequence[Any]]) -> dict[str, float] | None:
        lats: list[float] = []
        lons: list[float] = []
        for lat, lon, _rsrp in values:
            if math.isfinite(float(lat)) and math.isfinite(float(lon)):
                lats.append(float(lat))
                lons.append(float(lon))
        if not lats:
            return None
        min_lat, max_lat = min(lats), max(lats)
        min_lon, max_lon = min(lons), max(lons)
        lat_pad = max((max_lat - min_lat) * _PADDING_RATIO, 1e-6)
        lon_pad = max((max_lon - min_lon) * _PADDING_RATIO, 1e-6)
        return {
            "min_lat": max(-90.0, min_lat - lat_pad),
            "max_lat": min(90.0, max_lat + lat_pad),
            "min_lon": max(-180.0, min_lon - lon_pad),
            "max_lon": min(180.0, max_lon + lon_pad),
        }


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)

