"""基站工参表 t_site_cell 的 DAO（schema v5）。

工参的小区唯一标识为 (project_id, pci, ci)；导入时优先走 upsert_cell，
让同一小区重复导入不会产生重复行。

English: query helpers join the neighbor count in SQL to avoid N+1 queries in
the site-cell table. Keep the alias ``neighbor_count`` stable for the UI.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping

from db.dao.base_dao import BaseDAO
from db.models import SiteCell


class SiteCellDAO(BaseDAO):
    table = "t_site_cell"
    pk = "site_cell_id"
    columns = (
        "site_cell_id",
        "project_id",
        "site_name",
        "cell_name",
        "pci",
        "ci",
        "enb_id",
        "tac",
        "earfcn",
        "band",
        "bandwidth",
        "longitude",
        "latitude",
        "address",
        "remark",
        "create_time",
        "update_time",
    )
    model_cls = SiteCell

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_project(
        self,
        project_id: int,
        keyword: str | None = None,
    ) -> list[sqlite3.Row]:
        sql = [
            "SELECT c.*, COALESCE(n.neighbor_count, 0) AS neighbor_count "
            "FROM t_site_cell c "
            "LEFT JOIN ("
            "  SELECT site_cell_id, COUNT(*) AS neighbor_count "
            "    FROM t_cell_neighbor GROUP BY site_cell_id"
            ") n ON n.site_cell_id = c.site_cell_id "
            "WHERE c.project_id = :pid"
        ]
        params: dict[str, Any] = {"pid": int(project_id)}
        if keyword:
            sql.append(
                " AND (c.site_name LIKE :kw OR c.cell_name LIKE :kw "
                "OR CAST(c.ci AS TEXT) LIKE :kw OR CAST(c.pci AS TEXT) LIKE :kw)"
            )
            params["kw"] = f"%{keyword}%"
        sql.append(" ORDER BY c.site_name COLLATE NOCASE, c.cell_name COLLATE NOCASE, c.site_cell_id")
        return self.db.query_all("".join(sql), params)

    def get_by_identity(self, project_id: int, pci: int, ci: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_site_cell WHERE project_id = ? AND pci = ? AND ci = ?",
            (int(project_id), int(pci), int(ci)),
        )

    def find_by_pci(self, project_id: int, pci: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_site_cell WHERE project_id = ? AND pci = ? "
            "ORDER BY cell_name COLLATE NOCASE, site_cell_id",
            (int(project_id), int(pci)),
        )

    def count_by_project(self, project_id: int) -> int:
        return self.count("project_id = ?", (int(project_id),))

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def upsert_cell(self, data: Mapping[str, Any]) -> int:
        """按 (project_id, pci, ci) UPSERT，返回受影响行数。"""
        return self.upsert(data, conflict_columns=("project_id", "pci", "ci"))

    def delete_by_project(self, project_id: int) -> int:
        return self.delete_where("project_id = ?", (int(project_id),))
