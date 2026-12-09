"""工参邻区关系表 t_cell_neighbor 的 DAO（schema v5）。

与采样邻区表 t_lte_neighbor_cell 区分：本表是人工维护的「工参邻区」，
不是某次采样的测量值。界面编辑一个小区时通常整组替换，所以提供
replace_for_cell（先删后插，同一事务）。

English: ``replace_for_cell`` is atomic by contract. Do not replace it with
per-row save calls, which would leave a half-edited neighbor group on failure.
"""

from __future__ import annotations

import sqlite3
from typing import Iterable, Mapping

from db.dao.base_dao import BaseDAO
from db.models import CellNeighbor


class CellNeighborDAO(BaseDAO):
    table = "t_cell_neighbor"
    pk = "neighbor_id"
    columns = (
        "neighbor_id",
        "site_cell_id",
        "neighbor_pci",
        "neighbor_ci",
        "neighbor_earfcn",
        "neighbor_band",
        "rsrp",
        "remark",
        "create_time",
    )
    model_cls = CellNeighbor

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_cell(self, site_cell_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_cell_neighbor WHERE site_cell_id = ? "
            "ORDER BY neighbor_pci, neighbor_earfcn, neighbor_id",
            (int(site_cell_id),),
        )

    def count_by_cell(self, site_cell_id: int) -> int:
        return self.count("site_cell_id = ?", (int(site_cell_id),))

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def replace_for_cell(
        self,
        site_cell_id: int,
        rows: Iterable[Mapping[str, Any]],
    ) -> int:
        """整组替换某小区的邻区；空列表表示清空邻区。"""
        site_cell_id = int(site_cell_id)
        prepared = [
            {**dict(row), "site_cell_id": site_cell_id}
            for row in rows
        ]
        with self.db.transaction():
            self.delete_by_cell(site_cell_id)
            if not prepared:
                return 0
            return self.insert_many(prepared)

    def delete_by_cell(self, site_cell_id: int) -> int:
        return self.delete_where("site_cell_id = ?", (int(site_cell_id),))
