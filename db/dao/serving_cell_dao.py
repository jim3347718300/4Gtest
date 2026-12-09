"""服务小区表 t_lte_serving_cell 的 DAO（全量射频数据 + 点位聚合统计）。"""

from __future__ import annotations

import sqlite3
from typing import Any

from db.dao.base_dao import BaseDAO
from db.models import ServingCell

_SUMMARY_SQL = """
    SELECT COUNT(*)                    AS record_cnt,
           ROUND(AVG(rsrp), 2)         AS rsrp_avg,
           ROUND(MIN(rsrp), 2)         AS rsrp_min,
           ROUND(MAX(rsrp), 2)         AS rsrp_max,
           ROUND(AVG(rsrq), 2)         AS rsrq_avg,
           ROUND(AVG(sinr), 2)         AS sinr_avg,
           ROUND(AVG(rssi), 2)         AS rssi_avg,
           ROUND(AVG(mac_throughput),2) AS dl_throughput_avg,
           ROUND(AVG(bler), 4)         AS bler_avg,
           ROUND(AVG(tx_power), 2)     AS tx_power_avg,
           MAX(sample_time)            AS last_sample_time
      FROM t_lte_serving_cell
"""


class ServingCellDAO(BaseDAO):
    table = "t_lte_serving_cell"
    pk = "record_id"
    columns = (
        "record_id",
        "point_id",
        "sample_time",
        "network_mode",
        "mcc",
        "mnc",
        "enb_id",
        "ci",
        "pci",
        "tac",
        "earfcn_dl",
        "earfcn_ul",
        "band",
        "bandwidth",
        "rsrp",
        "rsrq",
        "sinr",
        "rssi",
        "tx_power",
        "ta",
        "mimo_rank",
        "dl_modulation",
        "ul_modulation",
        "prb_count",
        "mac_throughput",
        "bler",
        "sample_count",
        "raw_json",
    )
    model_cls = ServingCell

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_point(self, point_id: int, limit: int | None = None, offset: int = 0) -> list[sqlite3.Row]:
        sql = "SELECT * FROM t_lte_serving_cell WHERE point_id = ? ORDER BY sample_time, record_id"
        params: list[Any] = [point_id]
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        return self.db.query_all(sql, tuple(params))

    def latest_by_point(self, point_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_lte_serving_cell WHERE point_id = ? "
            "ORDER BY sample_time DESC, record_id DESC LIMIT 1",
            (point_id,),
        )

    def latest_sample_time(self, point_id: int) -> str | None:
        return self.db.query_scalar(
            "SELECT MAX(sample_time) FROM t_lte_serving_cell WHERE point_id = ?", (point_id,)
        )

    def aggregate_point(self, point_id: int) -> dict[str, Any]:
        """单点射频指标聚合（界面"点位详情"和勘测表回填都取这里）。"""
        row = self.db.query_one(_SUMMARY_SQL + " WHERE point_id = ?", (point_id,))
        return dict(row) if row is not None else {}

    def aggregate_project(self, project_id: int, floor: str | None = None) -> dict[str, Any]:
        """工程/楼层射频指标聚合；``floor`` 为空时统计整个工程。"""
        sql = _SUMMARY_SQL.replace(
            "FROM t_lte_serving_cell",
            "FROM t_lte_serving_cell s "
            "JOIN t_sample_point p ON p.point_id = s.point_id "
            "WHERE p.project_id = ?",
        )
        params: list[Any] = [project_id]
        if floor is not None:
            sql += " AND p.floor = ?"
            params.append(floor)
        row = self.db.query_one(sql, tuple(params))
        return dict(row) if row is not None else {}

    def distinct_cells(self, project_id: int) -> list[sqlite3.Row]:
        """工程内出现过的服务小区清单（用于 PCI/频点核查）。"""
        return self.db.query_all(
            """
            SELECT s.pci, s.earfcn_dl, s.band, s.ci, s.enb_id, COUNT(*) AS sample_cnt,
                   ROUND(AVG(s.rsrp), 2) AS rsrp_avg
              FROM t_lte_serving_cell s
              JOIN t_sample_point p ON p.point_id = s.point_id
             WHERE p.project_id = ?
             GROUP BY s.pci, s.earfcn_dl, s.band, s.ci, s.enb_id
             ORDER BY sample_cnt DESC
            """,
            (project_id,),
        )

    def count_by_point(self, point_id: int) -> int:
        return self.count("point_id = ?", (point_id,))

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def add_many(self, records: list[dict[str, Any]]) -> int:
        return self.insert_many(records)

    def delete_by_point(self, point_id: int) -> int:
        return self.delete_where("point_id = ?", (point_id,))
