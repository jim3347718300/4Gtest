"""逐样本轨迹表 t_sample_trace 的 DAO（schema v5）。

轨迹是采样时点的扁平快照：射频指标、服务小区标识、GNSS、邻区/事件 JSON
都放在一行里，便于按会话做回放和地图连线，不反查原始采样表。

English: ``sample_time, trace_id`` is the stable replay order. JSON columns are
denormalized on purpose; readers must tolerate missing/older keys.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Mapping, Sequence

from db.dao.base_dao import BaseDAO
from db.models import SampleTrace, now_text


class SampleTraceDAO(BaseDAO):
    table = "t_sample_trace"
    pk = "trace_id"
    columns = (
        "trace_id",
        "session_id",
        "project_id",
        "point_id",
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
        "events_json",
        "raw_json",
        "create_time",
    )
    model_cls = SampleTrace

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_session(
        self,
        session_id: int,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        sql = [
            "SELECT * FROM t_sample_trace WHERE session_id = :sid "
            "ORDER BY sample_time, trace_id"
        ]
        params: dict[str, Any] = {"sid": int(session_id)}
        if limit is not None:
            sql.append(" LIMIT :limit")
            params["limit"] = int(limit)
            if offset:
                sql.append(" OFFSET :offset")
                params["offset"] = int(offset)
        return self.db.query_all("".join(sql), params)

    def list_by_point(
        self,
        point_id: int,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        sql = [
            "SELECT * FROM t_sample_trace WHERE point_id = :pid "
            "ORDER BY sample_time, trace_id"
        ]
        params: dict[str, Any] = {"pid": int(point_id)}
        if limit is not None:
            sql.append(" LIMIT :limit")
            params["limit"] = int(limit)
            if offset:
                sql.append(" OFFSET :offset")
                params["offset"] = int(offset)
        return self.db.query_all("".join(sql), params)

    def list_by_project(
        self,
        project_id: int,
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        sql = ["SELECT * FROM t_sample_trace WHERE project_id = :pid"]
        params: dict[str, Any] = {"pid": int(project_id)}
        if start_time:
            sql.append(" AND sample_time >= :start")
            params["start"] = start_time
        if end_time:
            sql.append(" AND sample_time <= :end")
            params["end"] = end_time
        sql.append(" ORDER BY sample_time, trace_id")
        if limit is not None:
            sql.append(" LIMIT :limit")
            params["limit"] = int(limit)
            if offset:
                sql.append(" OFFSET :offset")
                params["offset"] = int(offset)
        return self.db.query_all("".join(sql), params)

    def latest_by_session(self, session_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_sample_trace WHERE session_id = ? "
            "ORDER BY sample_time DESC, trace_id DESC LIMIT 1",
            (int(session_id),),
        )

    def count_by_session(self, session_id: int) -> int:
        return self.count("session_id = ?", (int(session_id),))

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def bulk_insert(
        self,
        rows: Iterable[Mapping[str, Any]],
        columns: Sequence[str] | None = None,
    ) -> int:
        return self.insert_many(rows, columns=columns)

    def sync_session_count(self, session_id: int) -> int:
        """把会话的 sample_count 刷新为轨迹实际条数（落库后调用）。"""
        session_id = int(session_id)
        count = self.count_by_session(session_id)
        self.db.execute(
            "UPDATE t_test_session SET sample_count = ?, update_time = ? "
            "WHERE session_id = ?",
            (count, now_text(), session_id),
        )
        return count

    def delete_by_session(self, session_id: int) -> int:
        return self.delete_where("session_id = ?", (int(session_id),))

    def delete_by_point(self, point_id: int) -> int:
        return self.delete_where("point_id = ?", (int(point_id),))
