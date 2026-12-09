"""室内扫图采样表 t_heatmap_scan 的 DAO（schema v7）。

扫图样本与测试点位无关：每行是一次 GPS 定位 + 射频指标快照，只服务热力图。
``sample_time, scan_id`` 是稳定回放顺序；邻区明细以 JSON 冗余保存，读端需容忍缺键。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Mapping, Sequence

from db.dao.base_dao import BaseDAO
from db.models import HeatmapScan


class HeatmapScanDAO(BaseDAO):
    table = "t_heatmap_scan"
    pk = "scan_id"
    columns = (
        "scan_id",
        "project_id",
        "map_id",
        "sample_time",
        "source",
        "rsrp",
        "rsrq",
        "sinr",
        "rssi",
        "level",
        "pci",
        "ci",
        "enb_id",
        "tac",
        "earfcn",
        "band",
        "bandwidth",
        "latitude",
        "longitude",
        "altitude",
        "speed",
        "bearing",
        "accuracy_h",
        "accuracy_v",
        "neighbors_json",
        "raw_json",
        "create_time",
    )
    model_cls = HeatmapScan

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_map(
        self,
        project_id: int,
        map_id: int,
        *,
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        sql = [
            "SELECT * FROM t_heatmap_scan "
            "WHERE project_id = :pid AND map_id = :mid"
        ]
        params: dict[str, Any] = {"pid": int(project_id), "mid": int(map_id)}
        if start_time:
            sql.append(" AND sample_time >= :start")
            params["start"] = str(start_time)
        if end_time:
            sql.append(" AND sample_time <= :end")
            params["end"] = str(end_time)
        sql.append(" ORDER BY sample_time, scan_id")
        if limit is not None:
            sql.append(" LIMIT :limit")
            params["limit"] = int(limit)
            if offset:
                sql.append(" OFFSET :offset")
                params["offset"] = int(offset)
        return self.db.query_all("".join(sql), params)

    def list_recent(
        self, project_id: int, map_id: int, limit: int = 50
    ) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_heatmap_scan "
            "WHERE project_id = ? AND map_id = ? "
            "ORDER BY sample_time DESC, scan_id DESC LIMIT ?",
            (int(project_id), int(map_id), max(1, int(limit))),
        )

    def latest_by_map(self, project_id: int, map_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_heatmap_scan "
            "WHERE project_id = ? AND map_id = ? "
            "ORDER BY sample_time DESC, scan_id DESC LIMIT 1",
            (int(project_id), int(map_id)),
        )

    def count_by_map(self, project_id: int, map_id: int) -> int:
        return self.count("project_id = ? AND map_id = ?", (int(project_id), int(map_id)))

    def time_range(self, project_id: int, map_id: int) -> tuple[str, str]:
        row = self.db.query_one(
            "SELECT MIN(sample_time) AS first_time, MAX(sample_time) AS last_time "
            "FROM t_heatmap_scan WHERE project_id = ? AND map_id = ?",
            (int(project_id), int(map_id)),
        )
        if row is None:
            return "", ""
        return str(row["first_time"] or ""), str(row["last_time"] or "")

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def bulk_insert(
        self,
        rows: Iterable[Mapping[str, Any]],
        columns: Sequence[str] | None = None,
    ) -> int:
        return self.insert_many(rows, columns=columns)

    def delete_by_map(self, project_id: int, map_id: int) -> int:
        return self.delete_where(
            "project_id = ? AND map_id = ?", (int(project_id), int(map_id))
        )
