"""地图布点业务层：楼层平面图导入/更换/删除 + 点位标记摆放。

第一版范围（与产品确认）：图片 + PDF。
* PNG / JPEG / BMP 位图由本服务直接校验入库；
* PDF / TIFF 由 ``gui/map_image.py`` 渲染成 PNG 后再调用 :meth:`import_floor_map`；
* DXF / DWG 明确拒绝，并提示现场「另存为 PDF/PNG」（不引入 ODA / LibreDWG / ezdxf）。

坐标约定：标记一律存归一化值 0~1（数据库 CHECK 兜底），
所以换图、缩放、改分辨率都不会影响已经布好的点位。
"""

from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from db.dao.map_anchor_dao import MapAnchorDAO
from db.dao.map_layer_dao import MapLayerDAO
from db.dao.point_marker_dao import PointMarkerDAO
from db.dao.project_dao import ProjectDAO
from db.dao.sample_point_dao import SamplePointDAO
from db.exceptions import DuplicateRecordError, RecordNotFoundError
from db.models import (
    MAP_BINARY_FORMATS,
    MAP_CAD_FORMATS,
    MAP_LAYER_KIND,
    MAP_SOURCE_FORMAT,
    MarkerProgress,
    check_normalized,
)
from services.indoor_geometry import IndoorGeometryError, SimilarityTransform
from services.point_template_service import Floor

# 单张图上限：20 MB / 长边 4096 像素（再大手机端也看不清，只会拖慢界面）
MAX_MAP_BYTES = 20 * 1024 * 1024
MAX_MAP_EDGE = 4096
DEFAULT_LAYER_NAME = "平面图"
MAX_LAYER_NAME_LEN = 40

CAD_IMPORT_HINT = "第一版暂不支持直接导入 DXF/DWG：请在 CAD 中「另存为」PDF 或 PNG 后再导入。"


class MapError(ValueError):
    """地图布点的业务错误（提示语可直接展示给现场人员）。"""


class MapFormatError(MapError):
    """文件格式 / 数据损坏。"""


class MapNotSupportedError(MapError):
    """当前版本明确不支持的格式（DXF/DWG/PDF 直读等）。"""


# ---------------------------------------------------------------------------
# 位图探测（不依赖 Qt / Pillow，只解析文件头）
# ---------------------------------------------------------------------------
_JPEG_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)


def _jpeg_size(data: bytes) -> tuple[int, int]:
    index, total = 2, len(data)
    while index + 9 < total:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        if marker == 0xD9:
            break
        segment = int.from_bytes(data[index + 2 : index + 4], "big")
        if segment < 2:
            break
        if marker in _JPEG_SOF_MARKERS:
            height = int.from_bytes(data[index + 5 : index + 7], "big")
            width = int.from_bytes(data[index + 7 : index + 9], "big")
            if width and height:
                return width, height
            break
        index += 2 + segment
    raise MapFormatError("JPEG 文件已损坏或读不到像素尺寸")


def _bmp_size(data: bytes) -> tuple[int, int]:
    if len(data) < 26:
        raise MapFormatError("BMP 文件已损坏（文件头不完整）")
    header_size = int.from_bytes(data[14:18], "little")
    if header_size < 40:
        raise MapFormatError("BMP 只支持 BITMAPINFOHEADER 及以上的文件头")
    width = int.from_bytes(data[18:22], "little", signed=True)
    height = int.from_bytes(data[22:26], "little", signed=True)
    if not width or not height:
        raise MapFormatError("BMP 文件宽高为 0")
    return abs(width), abs(height)


def probe_image(data: bytes) -> tuple[str, int, int]:
    """识别位图格式并返回 ``(格式, 宽, 高)``，无法识别时抛 MapFormatError。"""
    if not data:
        raise MapFormatError("平面图数据为空")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(data) < 24 or data[12:16] != b"IHDR":
            raise MapFormatError("PNG 文件已损坏（缺少 IHDR 信息）")
        width, height = struct.unpack(">II", data[16:24])
        return "png", int(width), int(height)
    if data[:2] == b"\xff\xd8":
        width, height = _jpeg_size(data)
        return "jpeg", width, height
    if data[:2] == b"BM":
        width, height = _bmp_size(data)
        return "bmp", width, height
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        raise MapFormatError("TIFF 请从「地图布点」页导入（界面会自动转成 PNG）")
    raise MapFormatError("不是可识别的图片数据（支持 PNG / JPEG / BMP）")


# ---------------------------------------------------------------------------
# 返回值
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ImportedMap:
    """一次导入/更换的结果（界面提示用）。"""

    map_id: int
    project_id: int
    floor: str
    layer_name: str
    source_format: str
    width: int
    height: int
    byte_size: int
    page_count: int
    sha256: str
    replaced: bool = False

    def summary(self) -> str:
        action = "已更换" if self.replaced else "已导入"
        label = MAP_SOURCE_FORMAT.get(self.source_format, self.source_format)
        pages = f"第 {self.page_count} 页，" if self.page_count > 1 else ""
        return (
            f"{action} {self.floor} 平面图（{label}，{pages}"
            f"{self.width}×{self.height}，{self.byte_size / 1024:.0f} KB）"
        )


@dataclass(frozen=True)
class MapImage:
    """从库里取出的位图（GUI 直接构造 QImage）。"""

    map_id: int
    project_id: int
    floor: str
    layer_name: str
    source_format: str
    data: bytes
    width: int
    height: int
    source_page: int
    page_count: int


@dataclass(frozen=True)
class MapDeleteResult:
    map_id: int
    markers: int

    def summary(self) -> str:
        return f"已删除平面图，连带删除 {self.markers} 个点位标记"


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------
class MapService:
    """地图布点的全部写库动作（页面里不出现 SQL）。"""

    def __init__(self, db) -> None:
        self.db = db
        self.layer_dao = MapLayerDAO(db)
        self.marker_dao = PointMarkerDAO(db)
        self.anchor_dao = MapAnchorDAO(db)
        self.point_dao = SamplePointDAO(db)
        self.project_dao = ProjectDAO(db)

    # ------------------------------------------------------------------
    # 平面图导入 / 更换 / 删除
    # ------------------------------------------------------------------
    def import_floor_map(
        self,
        project_id: int,
        floor: str,
        image: bytes,
        *,
        source_format: str | None = None,
        layer_name: str = DEFAULT_LAYER_NAME,
        layer_kind: str = "floor",
        original_name: str = "",
        source_page: int = 1,
        page_count: int = 1,
        render_meta: Mapping[str, Any] | None = None,
        remark: str | None = None,
        replace: bool = False,
    ) -> ImportedMap:
        """把一张位图挂到指定楼层；同名图层已存在时由 ``replace`` 决定覆盖或报错。"""
        project = self._require_editable_project(project_id)
        floor_name = Floor.parse(floor).name
        name = self._clean_layer_name(layer_name)
        kind = self._check_member(MAP_LAYER_KIND, layer_kind, "图层类型")
        page, total_pages = self._check_pages(source_page, page_count)
        fmt, width, height, digest = self._prepare_image(image, source_format=source_format)

        existing = self.layer_dao.find_layer(project["project_id"], floor_name, name)
        if existing is not None:
            if not replace:
                raise DuplicateRecordError(
                    f"{floor_name} 已导入「{name}」，请点「更换平面图」或改图层名称后再导入"
                )
            return self.replace_floor_map(
                existing["map_id"],
                image,
                source_format=source_format,
                original_name=original_name,
                source_page=page,
                page_count=total_pages,
                render_meta=render_meta,
            )

        data: dict[str, Any] = {
            "project_id": int(project["project_id"]),
            "floor": floor_name,
            "layer_name": name,
            "layer_kind": kind,
            "source_format": fmt,
            "storage_kind": "blob",
            "image_data": image,
            "original_name": str(original_name or "")[:255] or None,
            "source_page": page,
            "page_count": total_pages,
            "image_width": width,
            "image_height": height,
            "byte_size": len(image),
            "sha256": digest,
            "visible": 1,
            "z_order": 0,
            "opacity": 1.0,
            "render_meta": self._json_text(render_meta),
            "remark": str(remark or "").strip() or None,
        }
        with self.db.transaction():
            map_id = self.layer_dao.insert(data)
            self.project_dao.touch(project["project_id"])
        return ImportedMap(
            map_id=map_id,
            project_id=int(project["project_id"]),
            floor=floor_name,
            layer_name=name,
            source_format=fmt,
            width=width,
            height=height,
            byte_size=len(image),
            page_count=total_pages,
            sha256=digest,
            replaced=False,
        )

    def replace_floor_map(
        self,
        map_id: int,
        image: bytes,
        *,
        source_format: str | None = None,
        original_name: str = "",
        source_page: int = 1,
        page_count: int = 1,
        render_meta: Mapping[str, Any] | None = None,
    ) -> ImportedMap:
        """换图但保留 map_id：图上已经摆好的点位标记继续有效。"""
        layer = self._require_layer(map_id)
        self._require_editable_project(layer["project_id"])
        page, total_pages = self._check_pages(source_page, page_count)
        fmt, width, height, digest = self._prepare_image(image, source_format=source_format)
        fields = {
            "source_format": fmt,
            "storage_kind": "blob",
            "image_data": image,
            "image_width": width,
            "image_height": height,
            "byte_size": len(image),
            "sha256": digest,
            "source_page": page,
            "page_count": total_pages,
            "render_meta": self._json_text(render_meta),
        }
        if original_name:
            fields["original_name"] = str(original_name)[:255]
        with self.db.transaction():
            # 换底图 = 坐标系变了：旧矩阵和锚点快照不能再用于新图。
            self._invalidate_georeference(int(map_id))
            self.layer_dao.replace_image(map_id, fields)
            self.project_dao.touch(layer["project_id"])
        return ImportedMap(
            map_id=int(layer["map_id"]),
            project_id=int(layer["project_id"]),
            floor=str(layer["floor"]),
            layer_name=str(layer["layer_name"]),
            source_format=fmt,
            width=width,
            height=height,
            byte_size=len(image),
            page_count=total_pages,
            sha256=digest,
            replaced=True,
        )

    def delete_floor_map(self, map_id: int) -> MapDeleteResult:
        layer = self._require_layer(map_id)
        self._require_editable_project(layer["project_id"])
        with self.db.transaction():
            markers = self.marker_dao.delete_by_map(map_id)
            self.layer_dao.delete(map_id)
            self.project_dao.touch(layer["project_id"])
        return MapDeleteResult(map_id=int(layer["map_id"]), markers=int(markers))

    # ------------------------------------------------------------------
    # 平面图查询
    # ------------------------------------------------------------------
    def list_floor_maps(self, project_id: int) -> list[Any]:
        """楼层图层元数据列表（不含 image_data）。"""
        return self.layer_dao.list_by_project(int(project_id))

    def floor_map(self, project_id: int, floor: str, layer_name: str | None = None):
        floor_name = Floor.parse(floor).name
        return self.layer_dao.find_layer(int(project_id), floor_name, layer_name)

    def floors_with_map(self, project_id: int) -> dict[str, int]:
        return self.layer_dao.floors_with_map(int(project_id))

    def load_map_image(self, map_id: int) -> MapImage:
        row = self.layer_dao.get_image(map_id)
        if row is None:
            raise RecordNotFoundError(f"平面图不存在：map_id={map_id}")
        data = row["image_data"]
        if not data:
            raise MapError("该图层没有内嵌位图（可能是外链文件或远程图层）")
        return MapImage(
            map_id=int(row["map_id"]),
            project_id=int(row["project_id"]),
            floor=str(row["floor"]),
            layer_name=str(row["layer_name"]),
            source_format=str(row["source_format"]),
            data=bytes(data),
            width=int(row["image_width"] or 0),
            height=int(row["image_height"] or 0),
            source_page=int(row["source_page"] or 1),
            page_count=int(row["page_count"] or 1),
        )

    # ------------------------------------------------------------------
    # 点位标记
    # ------------------------------------------------------------------
    def place_marker(
        self,
        map_id: int,
        point_id: int,
        x_norm: float,
        y_norm: float,
        note: str | None = None,
    ) -> int:
        """在图上摆放/移动一个点位，返回 marker_id。"""
        layer = self._require_layer(map_id)
        self._require_editable_project(layer["project_id"])
        point = self._require_point(point_id)
        if int(point["project_id"]) != int(layer["project_id"]):
            raise MapError("该采样点不属于当前工程，不能布到这张平面图上")
        if str(point["floor"]) != str(layer["floor"]):
            raise MapError(
                f"点位「{point['point_name']}」在 {point['floor']}，"
                f"与当前平面图楼层 {layer['floor']} 不一致"
            )
        x_value, y_value = self._norm_pair(x_norm, y_norm)
        existing = self.marker_dao.get_by_point(layer["map_id"], point["point_id"])
        with self.db.transaction():
            # 已勾选的 GPS 基点被重新摆放后，旧配准立即失效（非基点移动不受影响）。
            if existing is not None and int(existing["gps_anchor"] or 0):
                self._invalidate_georeference(int(layer["map_id"]))
            self.marker_dao.upsert_marker(
                layer["map_id"], point["point_id"], x_value, y_value, note
            )
            self.project_dao.touch(layer["project_id"])
        marker = self.marker_dao.get_by_point(layer["map_id"], point["point_id"])
        return int(marker["marker_id"]) if marker is not None else 0

    def move_marker(self, marker_id: int, x_norm: float, y_norm: float) -> int:
        marker = self._require_marker(marker_id)
        layer = self._require_layer(marker["map_id"])
        self._require_editable_project(layer["project_id"])
        x_value, y_value = self._norm_pair(x_norm, y_norm)
        with self.db.transaction():
            changed = self.marker_dao.move(marker_id, x_value, y_value)
            if int(marker["gps_anchor"] or 0):
                self._invalidate_georeference(int(layer["map_id"]))
            self.project_dao.touch(layer["project_id"])
        return changed

    def remove_marker(self, marker_id: int) -> int:
        marker = self._require_marker(marker_id)
        layer = self._require_layer(marker["map_id"])
        self._require_editable_project(layer["project_id"])
        with self.db.transaction():
            if int(marker["gps_anchor"] or 0):
                self._invalidate_georeference(int(layer["map_id"]))
            deleted = self.marker_dao.delete(marker_id)
            self.project_dao.touch(layer["project_id"])
        return deleted

    def markers(self, map_id: int) -> list[Any]:
        return self.marker_dao.list_by_map(int(map_id))

    def marker_points(self, project_id: int) -> dict[int, Any]:
        """point_id -> 标记行（点位列表的「地图」列用）。"""
        return self.marker_dao.marker_index(int(project_id))

    def marker_progress(self, project_id: int, floor: str) -> MarkerProgress:
        floor_name = Floor.parse(floor).name
        total = self.point_dao.count(
            "project_id = ? AND floor = ?", (int(project_id), floor_name)
        )
        placed = self.marker_dao.count_detail(int(project_id), floor_name)
        return MarkerProgress(total=int(total), placed=int(placed))

    # ------------------------------------------------------------------
    # 预留接口：文件导入 / 地理配准（现在就有稳定的错误语义）
    # ------------------------------------------------------------------
    def import_layer_file(
        self,
        project_id: int,
        floor: str,
        path: str | Path,
        *,
        source_format: str | None = None,
        source_page: int = 1,
        layer_name: str = DEFAULT_LAYER_NAME,
        replace: bool = False,
    ) -> ImportedMap:
        """按文件后缀导入平面图（脚本 / 自动化入口）。

        PDF 需要 Qt 渲染，请走 GUI 的导入按钮；DXF/DWG 直接给出可执行的替代方案。
        """
        file = Path(path).expanduser()
        if not file.is_file():
            raise MapError(f"平面图文件不存在：{file}")
        fmt = str(source_format or file.suffix.lstrip(".")).lower()
        if fmt in MAP_CAD_FORMATS:
            raise MapNotSupportedError(CAD_IMPORT_HINT)
        if fmt == "pdf":
            raise MapNotSupportedError(
                "PDF 需要先在界面中渲染为位图：请到「采样点配置 → 地图布点」页点「导入平面图」"
            )
        if fmt == "tiff":
            raise MapNotSupportedError(
                "TIFF 请从「地图布点」页导入（界面会自动转成 PNG 后再入库）"
            )
        if fmt not in MAP_BINARY_FORMATS:
            raise MapNotSupportedError(f"不支持的平面图格式：{fmt or '未知'}")
        try:
            data = file.read_bytes()
        except OSError as exc:
            raise MapError(f"读取平面图失败：{file} -> {exc}") from exc
        return self.import_floor_map(
            project_id,
            floor,
            data,
            source_format=fmt,
            layer_name=layer_name,
            original_name=file.name,
            source_page=source_page,
            page_count=1,
            replace=replace,
        )

    def set_georeference(
        self,
        map_id: int,
        *,
        srid: int | None = 4326,
        geo_bounds: str | None = None,
        transform: str | None = None,
        scale_factor: float | None = None,
        scale_unit: str | None = None,
        clear_anchors: bool = False,
    ) -> None:
        """写入/清空图层配准字段（矩阵由 IndoorCalibrationService 计算）。"""
        layer = self._require_layer(map_id)
        self._require_editable_project(layer["project_id"])
        if transform is not None:
            try:
                payload = json.loads(str(transform))
                if not isinstance(payload, dict):
                    raise ValueError
                SimilarityTransform.from_payload(payload)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise MapError(f"配准矩阵格式错误：{exc}") from exc
        with self.db.transaction():
            self.layer_dao.set_georeference(
                int(map_id),
                srid=srid,
                geo_bounds=geo_bounds,
                transform=transform,
                scale_factor=scale_factor,
                scale_unit=scale_unit,
            )
            if clear_anchors:
                self.anchor_dao.delete_by_map(int(map_id))
            self.project_dao.touch(layer["project_id"])

    def clear_georeference(self, map_id: int, *, clear_anchors: bool = True) -> None:
        layer = self._require_layer(map_id)
        self._require_editable_project(layer["project_id"])
        with self.db.transaction():
            self._invalidate_georeference(int(map_id), clear_anchors=clear_anchors)
            self.project_dao.touch(layer["project_id"])

    def normalized_to_world(
        self, map_id: int, x_norm: float, y_norm: float
    ) -> tuple[float, float]:
        """归一化平面图坐标 -> 局部 ENU（E, N，米）。"""
        layer = self._require_layer(map_id)
        x_value, y_value = self._norm_pair(x_norm, y_norm)
        transform = self._transform_for_layer(layer)
        try:
            return transform.normalized_to_world(x_value, y_value)
        except IndoorGeometryError as exc:
            raise MapError(str(exc)) from exc

    def normalized_to_geo(
        self, map_id: int, x_norm: float, y_norm: float
    ) -> tuple[float, float]:
        """归一化平面图坐标 -> ``(lon, lat)``（WGS84）。"""
        layer = self._require_layer(map_id)
        x_value, y_value = self._norm_pair(x_norm, y_norm)
        transform = self._transform_for_layer(layer)
        try:
            return transform.normalized_to_lonlat(x_value, y_value)
        except IndoorGeometryError as exc:
            raise MapError(str(exc)) from exc

    def upsert_anchor(
        self,
        map_id: int,
        anchor_name: str,
        x_norm: float,
        y_norm: float,
        *,
        world_x: float | None = None,
        world_y: float | None = None,
        lon: float | None = None,
        lat: float | None = None,
    ) -> None:
        layer = self._require_layer(map_id)
        self._require_editable_project(layer["project_id"])
        name = str(anchor_name or "").strip()
        if not name:
            raise MapError("配准控制点名称不能为空")
        x_value, y_value = self._norm_pair(x_norm, y_norm)
        if lon is not None and not -180.0 <= float(lon) <= 180.0:
            raise MapError(f"经度超出范围：{lon}")
        if lat is not None and not -90.0 <= float(lat) <= 90.0:
            raise MapError(f"纬度超出范围：{lat}")
        with self.db.transaction():
            self.anchor_dao.upsert_anchor(
                int(map_id),
                name,
                x_value,
                y_value,
                world_x=world_x,
                world_y=world_y,
                lon=lon,
                lat=lat,
            )
            self.project_dao.touch(layer["project_id"])

    def anchors(self, map_id: int) -> list[Any]:
        return self.anchor_dao.list_by_map(int(map_id))

    # ------------------------------------------------------------------
    # 内部校验
    # ------------------------------------------------------------------
    @staticmethod
    def _check_member(mapping: Mapping[str, str], value: Any, field_name: str) -> str:
        if value not in mapping:
            raise MapError(f"{field_name}取值非法：{value!r}，可选值：{', '.join(mapping)}")
        return str(value)

    @staticmethod
    def _norm_pair(x_norm: Any, y_norm: Any) -> tuple[float, float]:
        """归一化坐标校验；统一转成 MapError，界面只需 catch 一种异常。"""
        try:
            x_value = check_normalized(x_norm, "横坐标")
            y_value = check_normalized(y_norm, "纵坐标")
        except ValueError as exc:
            raise MapError(str(exc)) from exc
        return x_value, y_value

    @staticmethod
    def _clean_layer_name(value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise MapError("图层名称不能为空")
        if len(name) > MAX_LAYER_NAME_LEN:
            raise MapError(f"图层名称不能超过 {MAX_LAYER_NAME_LEN} 个字符")
        return name

    @staticmethod
    def _check_pages(source_page: int, page_count: int) -> tuple[int, int]:
        try:
            page = int(source_page)
            total = int(page_count)
        except (TypeError, ValueError) as exc:
            raise MapError("PDF 页码必须是整数") from exc
        if total < 1:
            total = 1
        if page < 1 or page > total:
            raise MapError(f"PDF 页码超出范围：第 {page} 页（共 {total} 页）")
        return page, total

    @staticmethod
    def _json_text(meta: Mapping[str, Any] | None) -> str | None:
        if not meta:
            return None
        return json.dumps(dict(meta), ensure_ascii=False, sort_keys=True)

    def _prepare_image(
        self, image: bytes, *, source_format: str | None = None
    ) -> tuple[str, int, int, str]:
        """校验位图并返回 (入库格式, 宽, 高, sha256)。"""
        if not image:
            raise MapFormatError("平面图数据为空")
        if len(image) > MAX_MAP_BYTES:
            raise MapError(
                f"平面图超过 {MAX_MAP_BYTES // (1024 * 1024)} MB，请先压缩或转成 PNG 后再导入"
            )
        data = bytes(image)
        detected, width, height = probe_image(data)
        if detected not in MAP_BINARY_FORMATS:  # pragma: no cover - probe_image 已限制
            raise MapFormatError(f"不支持的位图格式：{detected}")
        fmt = detected
        if source_format:
            fmt = self._check_member(MAP_SOURCE_FORMAT, str(source_format).lower(), "源文件格式")
            if fmt in MAP_CAD_FORMATS:
                raise MapNotSupportedError(CAD_IMPORT_HINT)
        if width <= 0 or height <= 0:
            raise MapFormatError("平面图像素尺寸非法")
        if max(width, height) > MAX_MAP_EDGE:
            raise MapError(
                f"平面图长边 {max(width, height)} 像素超过 {MAX_MAP_EDGE}，请先缩小后再导入"
            )
        digest = hashlib.sha256(data).hexdigest()
        return fmt, int(width), int(height), digest

    def _transform_for_layer(self, layer: Any) -> SimilarityTransform:
        text = layer["transform"]
        if not text:
            raise MapError("该平面图尚未完成室内配准：请先勾选 GPS 基点并计算配准")
        try:
            payload = json.loads(str(text))
            if not isinstance(payload, dict):
                raise ValueError("transform 不是 JSON 对象")
            return SimilarityTransform.from_payload(payload)
        except (TypeError, ValueError, json.JSONDecodeError, IndoorGeometryError) as exc:
            raise MapError(f"该平面图的配准参数已损坏，请重新计算：{exc}") from exc

    def _invalidate_georeference(self, map_id: int, *, clear_anchors: bool = True) -> None:
        """内部失效（调用方负责事务）：清矩阵/尺度/范围，必要时删锚点快照。"""
        self.layer_dao.clear_georeference(int(map_id))
        if clear_anchors:
            self.anchor_dao.delete_by_map(int(map_id))

    def _require_editable_project(self, project_id: Any):
        project = self.project_dao.get(int(project_id))
        if project is None:
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")
        if str(project["status"]) in ("completed", "archived"):
            raise MapError("工程已完成或归档，不能再调整平面图和布点（可在工程页重新开启测试）")
        return project

    def _require_layer(self, map_id: Any):
        layer = self.layer_dao.get_meta(int(map_id))
        if layer is None:
            raise RecordNotFoundError(f"平面图不存在：map_id={map_id}")
        return layer

    def _require_marker(self, marker_id: Any):
        marker = self.marker_dao.get(int(marker_id))
        if marker is None:
            raise RecordNotFoundError(f"点位标记不存在：marker_id={marker_id}")
        return marker

    def _require_point(self, point_id: Any):
        point = self.point_dao.get(int(point_id))
        if point is None:
            raise RecordNotFoundError(f"采样点不存在：point_id={point_id}")
        return point




