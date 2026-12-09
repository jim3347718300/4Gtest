"""离线地理底图/坐标源表 t_geo_source 的 DAO（schema v5）。

source_kind 记录原始坐标系（wgs84/gcj02/bd09/image）；地图页读取后用
services.coords 统一转换到 WGS84，不在库里保存转换结果，避免源文件更新后
坐标基准不一致。

English: ``upsert_source`` keys on ``(project_id, source_name)``. A basemap
rename therefore creates a new row rather than mutating the coordinate system
of an existing one.
"""

from __future__ import annotations

import sqlite3

from db.dao.base_dao import BaseDAO
from db.models import GeoSource


class GeoSourceDAO(BaseDAO):
    table = "t_geo_source"
    pk = "geo_id"
    columns = (
        "geo_id",
        "project_id",
        "source_name",
        "source_kind",
        "file_path",
        "url",
        "bounds_json",
        "transform_json",
        "remark",
        "create_time",
        "update_time",
    )
    model_cls = GeoSource

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_project(self, project_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_geo_source WHERE project_id = ? "
            "ORDER BY source_name COLLATE NOCASE, geo_id",
            (int(project_id),),
        )

    def get_by_name(self, project_id: int, source_name: str) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_geo_source WHERE project_id = ? AND source_name = ?",
            (int(project_id), str(source_name)),
        )

    def count_by_project(self, project_id: int) -> int:
        return self.count("project_id = ?", (int(project_id),))

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def upsert_source(self, data: dict) -> int:
        """按 (project_id, source_name) UPSERT（同名底图重复导入时覆盖元数据）。"""
        return self.upsert(data, conflict_columns=("project_id", "source_name"))

    def delete_by_project(self, project_id: int) -> int:
        return self.delete_where("project_id = ?", (int(project_id),))
