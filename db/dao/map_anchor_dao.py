"""室内配准控制点表 t_map_anchor 的 DAO（schema v2 建表，v6 启用）。

``t_map_anchor`` 保存的是一次配准计算时的快照：
* ``anchor_name`` 固定为 ``"{point_id}:{point_name}"``，便于追溯到采样点；
* ``world_x/world_y`` 是相对配准原点的局部 ENU 坐标（米）；
* ``lon/lat`` 是该基点多次 GPS 采样的中位数。

页面把“哪些标记是 GPS 基点”写在 ``t_point_marker.gps_anchor``；
本表的行只在“重新计算室内配准”成功后整体重建。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping

from db.dao.base_dao import BaseDAO
from db.models import MapAnchor


class MapAnchorDAO(BaseDAO):
    table = "t_map_anchor"
    pk = "anchor_id"
    columns = (
        "anchor_id",
        "map_id",
        "anchor_name",
        "x_norm",
        "y_norm",
        "world_x",
        "world_y",
        "lon",
        "lat",
        "create_time",
    )
    model_cls = MapAnchor

    def list_by_map(self, map_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_map_anchor WHERE map_id = ? ORDER BY anchor_id",
            (int(map_id),),
        )

    def count_by_map(self, map_id: int) -> int:
        return self.count("map_id = ?", (int(map_id),))

    def delete_by_map(self, map_id: int) -> int:
        return self.delete_where("map_id = ?", (int(map_id),))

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
    ) -> int:
        data: dict[str, Any] = {
            "map_id": int(map_id),
            "anchor_name": str(anchor_name),
            "x_norm": float(x_norm),
            "y_norm": float(y_norm),
            "world_x": None if world_x is None else float(world_x),
            "world_y": None if world_y is None else float(world_y),
            "lon": None if lon is None else float(lon),
            "lat": None if lat is None else float(lat),
        }
        return self.upsert(
            data,
            conflict_columns=("map_id", "anchor_name"),
            update_columns=("x_norm", "y_norm", "world_x", "world_y", "lon", "lat"),
        )

    def replace_map(
        self,
        map_id: int,
        anchors: list[Mapping[str, Any]],
    ) -> int:
        """整体替换一张图的锚点快照（调用方负责事务）。"""
        self.delete_by_map(map_id)
        if not anchors:
            return 0
        rows = [dict(anchor) for anchor in anchors]
        for row in rows:
            row["map_id"] = int(map_id)
        return self.insert_many(rows)
