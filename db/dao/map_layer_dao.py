"""地图图层表 t_map_layer 的 DAO。

位图（image_data）单独按需读取：列表/详情查询只取元数据列，
避免翻页或刷新时把几十 MB 的 BLOB 全部读进内存。
"""

from __future__ import annotations

import sqlite3
from typing import Any, ClassVar, Mapping

from db.dao.base_dao import BaseDAO
from db.models import MapLayer, now_text


class MapLayerDAO(BaseDAO):
    table = "t_map_layer"
    pk = "map_id"
    columns = (
        "map_id",
        "project_id",
        "floor",
        "layer_name",
        "layer_kind",
        "source_format",
        "storage_kind",
        "image_data",
        "file_path",
        "original_name",
        "source_page",
        "page_count",
        "image_width",
        "image_height",
        "byte_size",
        "sha256",
        "visible",
        "z_order",
        "opacity",
        "srid",
        "geo_bounds",
        "transform",
        "scale_factor",
        "scale_unit",
        "render_meta",
        "remark",
        "create_time",
        "update_time",
    )
    model_cls = MapLayer

    META_COLUMNS: ClassVar[tuple[str, ...]] = tuple(
        name for name in columns if name != "image_data"
    )
    META_SELECT: ClassVar[str] = ", ".join(META_COLUMNS)

    # ------------------------------------------------------------------
    # 查询（不取 BLOB）
    # ------------------------------------------------------------------
    def list_by_project(
        self,
        project_id: int,
        floor: str | None = None,
        *,
        include_hidden: bool = True,
    ) -> list[sqlite3.Row]:
        sql = [f"SELECT {self.META_SELECT} FROM t_map_layer WHERE project_id = :pid"]
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor is not None:
            sql.append(" AND floor = :floor")
            params["floor"] = str(floor)
        if not include_hidden:
            sql.append(" AND visible = 1")
        sql.append(" ORDER BY floor COLLATE NOCASE, z_order DESC, map_id")
        return self.db.query_all("".join(sql), params)

    def get_meta(self, map_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            f"SELECT {self.META_SELECT} FROM t_map_layer WHERE map_id = ?", (int(map_id),)
        )

    def find_layer(
        self, project_id: int, floor: str, layer_name: str | None = None
    ) -> sqlite3.Row | None:
        """取某楼层的一张图层（默认取可见且 z_order 最大的那张）。"""
        sql = [
            f"SELECT {self.META_SELECT} FROM t_map_layer",
            " WHERE project_id = :pid AND floor = :floor",
        ]
        params: dict[str, Any] = {"pid": int(project_id), "floor": str(floor)}
        if layer_name:
            sql.append(" AND layer_name = :name")
            params["name"] = str(layer_name)
        sql.append(" ORDER BY visible DESC, z_order DESC, map_id LIMIT 1")
        return self.db.query_one("".join(sql), params)

    def get_image(self, map_id: int) -> sqlite3.Row | None:
        """单独取位图（列表查询永远不会带上 image_data）。"""
        return self.db.query_one(
            """
            SELECT map_id, project_id, floor, layer_name, source_format, source_page,
                   page_count, image_data, image_width, image_height, byte_size, original_name
              FROM t_map_layer
             WHERE map_id = ?
            """,
            (int(map_id),),
        )

    def floor_names(self, project_id: int) -> list[str]:
        rows = self.db.query_all(
            "SELECT DISTINCT floor FROM t_map_layer "
            "WHERE project_id = ? AND floor <> '' ORDER BY floor COLLATE NOCASE",
            (int(project_id),),
        )
        return [str(row["floor"]) for row in rows]

    def floors_with_map(self, project_id: int) -> dict[str, int]:
        """楼层 -> map_id（界面楼层下拉里标记「已有平面图」）。"""
        rows = self.db.query_all(
            "SELECT floor, MAX(map_id) AS map_id FROM t_map_layer "
            "WHERE project_id = ? AND floor <> '' GROUP BY floor",
            (int(project_id),),
        )
        return {str(row["floor"]): int(row["map_id"]) for row in rows}

    def count_by_project(self, project_id: int) -> int:
        return self.count("project_id = ?", (int(project_id),))

    # ------------------------------------------------------------------
    # 写入 / 更新
    # ------------------------------------------------------------------
    def update_meta(self, map_id: int, **fields: Any) -> int:
        """只更新元数据（位图请用 replace_image）。"""
        fields.pop("map_id", None)
        fields.pop("image_data", None)
        if not fields:
            return 0
        fields["update_time"] = now_text()
        return self.update(int(map_id), **fields)

    def replace_image(self, map_id: int, data: Mapping[str, Any]) -> int:
        """更换位图 + 渲染信息，保留 map_id（图上已有的标记不会丢）。"""
        fields = {key: value for key, value in data.items() if key in self._column_set}
        fields.pop("map_id", None)
        return self.update_meta(int(map_id), **fields)

    # ------------------------------------------------------------------
    # 室内配准（t_map_layer.transform + scale_factor / geo_bounds）
    # ------------------------------------------------------------------
    def set_georeference(
        self,
        map_id: int,
        *,
        srid: int | None,
        geo_bounds: str | None,
        transform: str | None,
        scale_factor: float | None,
        scale_unit: str | None,
    ) -> int:
        """写入（或清空）地理配准字段；传 None 即失效旧矩阵。"""
        return self.update_meta(
            int(map_id),
            srid=srid,
            geo_bounds=geo_bounds,
            transform=transform,
            scale_factor=scale_factor,
            scale_unit=scale_unit,
        )

    def clear_georeference(self, map_id: int) -> int:
        return self.update_meta(
            int(map_id),
            srid=None,
            geo_bounds=None,
            transform=None,
            scale_factor=None,
            scale_unit=None,
        )
