"""网络性能测试表 t_performance_test 的 DAO（与采样点 1:1，UPSERT 覆盖）。"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping

from db.dao.base_dao import BaseDAO
from db.models import PerformanceTest

_UPDATE_COLUMNS = ("ping_avg", "ping_loss", "upload_speed", "download_speed", "test_time")


class PerformanceDAO(BaseDAO):
    table = "t_performance_test"
    pk = "perf_id"
    columns = (
        "perf_id",
        "point_id",
        "ping_avg",
        "ping_loss",
        "upload_speed",
        "download_speed",
        "test_time",
    )
    model_cls = PerformanceTest

    def upsert_by_point(self, data: Mapping[str, Any]) -> int:
        """按 point_id 覆盖写入（复测不产生重复行）。"""
        return self.upsert(
            data,
            conflict_columns=("point_id",),
            update_columns=_UPDATE_COLUMNS,
        )

    def get_by_point(self, point_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_performance_test WHERE point_id = ?", (point_id,)
        )

    def aggregate_project(self, project_id: int, floor: str | None = None) -> dict[str, Any]:
        """工程/楼层性能指标聚合；``floor`` 为空时统计整个工程。"""
        sql = """
            SELECT COUNT(*)                        AS tested_point_cnt,
                   ROUND(AVG(pf.ping_avg), 2)      AS ping_avg,
                   ROUND(AVG(pf.ping_loss), 2)     AS ping_loss_avg,
                   ROUND(AVG(pf.upload_speed), 2)   AS upload_avg,
                   ROUND(AVG(pf.download_speed), 2) AS download_avg,
                   MAX(pf.test_time)               AS last_test_time
              FROM t_performance_test pf
              JOIN t_sample_point p ON p.point_id = pf.point_id
             WHERE p.project_id = ?
        """
        params: list[Any] = [project_id]
        if floor is not None:
            sql += " AND p.floor = ?"
            params.append(floor)
        row = self.db.query_one(sql, tuple(params))
        return dict(row) if row is not None else {}

    def count_by_project(self, project_id: int) -> int:
        return int(
            self.db.query_scalar(
                "SELECT COUNT(*) FROM t_performance_test pf "
                "JOIN t_sample_point p ON p.point_id = pf.point_id "
                "WHERE p.project_id = ?",
                (project_id,),
            )
            or 0
        )

    def delete_by_point(self, point_id: int) -> int:
        return self.delete_where("point_id = ?", (point_id,))
