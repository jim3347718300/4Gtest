"""射频异常事件表 t_rf_event 的 DAO。"""

from __future__ import annotations

import sqlite3
from typing import Any

from db.dao.base_dao import BaseDAO
from db.models import RfEvent


class RfEventDAO(BaseDAO):
    table = "t_rf_event"
    pk = "event_id"
    columns = (
        "event_id",
        "project_id",
        "point_id",
        "event_time",
        "event_type",
        "event_detail",
        "before_pci",
        "after_pci",
        "rsrp_before",
        "sinr_before",
        "session_id",
    )
    model_cls = RfEvent

    def list_by_project(
        self,
        project_id: int,
        event_type: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        sql = ["SELECT * FROM t_rf_event WHERE project_id = :pid"]
        params: dict[str, Any] = {"pid": project_id}
        if event_type:
            sql.append(" AND event_type = :etype")
            params["etype"] = event_type
        if start_time:
            sql.append(" AND event_time >= :start")
            params["start"] = start_time
        if end_time:
            sql.append(" AND event_time <= :end")
            params["end"] = end_time
        sql.append(" ORDER BY event_time, event_id")
        if limit is not None:
            sql.append(" LIMIT :limit")
            params["limit"] = int(limit)
            if offset:
                sql.append(" OFFSET :offset")
                params["offset"] = int(offset)
        return self.db.query_all("".join(sql), params)

    def list_by_point(self, point_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_rf_event WHERE point_id = ? ORDER BY event_time, event_id",
            (point_id,),
        )

    def count_by_type(self, project_id: int, floor: str | None = None) -> list[sqlite3.Row]:
        """按事件类型统计；指定楼层时只统计关联到该层点位的事件。"""
        sql = ["SELECT e.event_type, COUNT(*) AS cnt FROM t_rf_event e"]
        params: list[Any] = [project_id]
        if floor is not None:
            sql.append(" JOIN t_sample_point p ON p.point_id = e.point_id")
        sql.append(" WHERE e.project_id = ?")
        if floor is not None:
            sql.append(" AND p.floor = ?")
            params.append(floor)
        sql.append(" GROUP BY e.event_type ORDER BY cnt DESC")
        return self.db.query_all("".join(sql), tuple(params))

    def latest(self, project_id: int, limit: int = 20) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_rf_event WHERE project_id = ? "
            "ORDER BY event_time DESC, event_id DESC LIMIT ?",
            (project_id, int(limit)),
        )

    def add_many(self, records: list[dict[str, Any]]) -> int:
        return self.insert_many(records)

    def delete_by_point(self, point_id: int) -> int:
        return self.delete_where("point_id = ?", (point_id,))

    def delete_by_project(self, project_id: int) -> int:
        return self.delete_where("project_id = ?", (project_id,))
