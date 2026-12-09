"""邻小区表 t_lte_neighbor_cell 的 DAO。"""

from __future__ import annotations

import sqlite3
from typing import Any

from db.dao.base_dao import BaseDAO
from db.models import NeighborCell


class NeighborCellDAO(BaseDAO):
    table = "t_lte_neighbor_cell"
    pk = "neighbor_id"
    columns = (
        "neighbor_id",
        "point_id",
        "sample_time",
        "pci",
        "earfcn",
        "band",
        "rsrp",
        "rsrq",
        "priority",
        "is_same_freq",
        "is_handover_candidate",
        "raw_json",
    )
    model_cls = NeighborCell

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_point(self, point_id: int, sample_time: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM t_lte_neighbor_cell WHERE point_id = :pid"
        params: dict[str, Any] = {"pid": point_id}
        if sample_time:
            sql += " AND sample_time = :ts"
            params["ts"] = sample_time
        sql += " ORDER BY rsrp DESC, neighbor_id"
        return self.db.query_all(sql, params)

    def latest_sample_time(self, point_id: int) -> str | None:
        return self.db.query_scalar(
            "SELECT MAX(sample_time) FROM t_lte_neighbor_cell WHERE point_id = ?", (point_id,)
        )

    def handover_candidates(self, point_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_lte_neighbor_cell "
            "WHERE point_id = ? AND is_handover_candidate = 1 "
            "ORDER BY rsrp DESC, neighbor_id",
            (point_id,),
        )

    def avg_rsrp_by_pci(self, point_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            """
            SELECT pci, earfcn, band, COUNT(*) AS sample_cnt,
                   ROUND(AVG(rsrp), 2) AS rsrp_avg,
                   ROUND(MAX(rsrp), 2) AS rsrp_max
              FROM t_lte_neighbor_cell
             WHERE point_id = ?
             GROUP BY pci, earfcn, band
             ORDER BY rsrp_avg DESC
            """,
            (point_id,),
        )

    def freq_stats(self, point_id: int) -> dict[str, int]:
        row = self.db.query_one(
            """
            SELECT COALESCE(SUM(CASE WHEN is_same_freq = 1 THEN 1 ELSE 0 END), 0) AS same_freq_cnt,
                   COALESCE(SUM(CASE WHEN is_same_freq = 0 THEN 1 ELSE 0 END), 0) AS diff_freq_cnt,
                   COALESCE(SUM(CASE WHEN is_handover_candidate = 1 THEN 1 ELSE 0 END), 0) AS handover_cnt
              FROM t_lte_neighbor_cell
             WHERE point_id = ?
            """,
            (point_id,),
        )
        return {key: int(row[key]) for key in row.keys()} if row is not None else {}

    def count_by_point(self, point_id: int) -> int:
        return self.count("point_id = ?", (point_id,))

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def add_many(self, records: list[dict[str, Any]]) -> int:
        return self.insert_many(records)

    def delete_by_point(self, point_id: int) -> int:
        return self.delete_where("point_id = ?", (point_id,))
