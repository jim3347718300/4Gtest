"""图上点位标记表 t_point_marker 的 DAO。

坐标是归一化值（0~1），与图片分辨率/缩放无关；图片换了标记仍然有效。
列表统一走视图 v_map_marker_detail，直接带出点位名称与测试状态。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from db.dao.base_dao import BaseDAO
from db.models import PointMarker, now_text


class PointMarkerDAO(BaseDAO):
    table = "t_point_marker"
    pk = "marker_id"
    columns = (
        "marker_id",
        "map_id",
        "point_id",
        "x_norm",
        "y_norm",
        "note",
        "gps_anchor",
        "create_time",
        "update_time",
    )
    model_cls = PointMarker

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_map(self, map_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM v_map_marker_detail WHERE map_id = ? ORDER BY marker_id",
            (int(map_id),),
        )

    def list_by_project(self, project_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM v_map_marker_detail WHERE project_id = ? ORDER BY map_id, marker_id",
            (int(project_id),),
        )

    def marker_index(self, project_id: int) -> dict[int, sqlite3.Row]:
        """point_id -> 视图行（点位列表上显示「已布点」用）。"""
        return {
            int(row["point_id"]): row
            for row in self.list_by_project(project_id)
        }

    def placed_point_ids(self, map_id: int) -> set[int]:
        return {
            int(row["point_id"])
            for row in self.db.query_all(
                "SELECT point_id FROM t_point_marker WHERE map_id = ?", (int(map_id),)
            )
        }

    def get_by_point(self, map_id: int, point_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_point_marker WHERE map_id = ? AND point_id = ?",
            (int(map_id), int(point_id)),
        )

    def count_by_map(self, map_id: int) -> int:
        return self.count("map_id = ?", (int(map_id),))

    def count_detail(self, project_id: int, floor: str) -> int:
        return int(
            self.db.query_scalar(
                "SELECT COUNT(*) FROM v_map_marker_detail WHERE project_id = ? AND map_floor = ?",
                (int(project_id), str(floor)),
            )
            or 0
        )

    # ------------------------------------------------------------------
    # 写入 / 移动 / 删除
    # ------------------------------------------------------------------
    def upsert_marker(
        self,
        map_id: int,
        point_id: int,
        x_norm: float,
        y_norm: float,
        note: str | None = None,
    ) -> int:
        """同一图层同一点位只保留一个标记（重复摆放即移动）。"""
        data: dict[str, Any] = {
            "map_id": int(map_id),
            "point_id": int(point_id),
            "x_norm": float(x_norm),
            "y_norm": float(y_norm),
            "note": note,
            "update_time": now_text(),
        }
        return self.upsert(
            data,
            conflict_columns=("map_id", "point_id"),
            update_columns=("x_norm", "y_norm", "note", "update_time"),
        )

    def move(self, marker_id: int, x_norm: float, y_norm: float) -> int:
        return self.update(
            int(marker_id), x_norm=float(x_norm), y_norm=float(y_norm), update_time=now_text()
        )

    def set_gps_anchor(self, marker_id: int, enabled: bool) -> int:
        """标记/取消「靠窗 GPS 基点」；配准矩阵由服务层负责失效。"""
        return self.update(
            int(marker_id),
            gps_anchor=1 if enabled else 0,
            update_time=now_text(),
        )

    def gps_anchor_index(self, map_id: int) -> dict[int, sqlite3.Row]:
        """point_id -> 基点标记行（配准服务收集锚点用）。"""
        return {
            int(row["point_id"]): row
            for row in self.db.query_all(
                "SELECT * FROM t_point_marker WHERE map_id = ? AND gps_anchor = 1",
                (int(map_id),),
            )
        }

    def count_gps_anchors(self, map_id: int) -> int:
        return self.count("map_id = ? AND gps_anchor = 1", (int(map_id),))

    def delete_by_map(self, map_id: int) -> int:
        return self.delete_where("map_id = ?", (int(map_id),))

    def delete_by_point(self, point_id: int) -> int:
        return self.delete_where("point_id = ?", (int(point_id),))
