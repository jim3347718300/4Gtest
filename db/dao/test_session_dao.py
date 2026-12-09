"""测试会话表 t_test_session 的 DAO（schema v5）。

会话是「一次连续测试」的组织单元：一个工程可以跑多次，每次生成一个
session，逐样本轨迹挂到 session 下。状态由 service 层校验流转，DAO 只做 SQL。

English: this DAO deliberately has no state-machine checks. Never call
``update(status=...)`` from GUI/collector code; use TraceCollectionService.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from db.dao.base_dao import BaseDAO
from db.models import TestSession, now_text


class TestSessionDAO(BaseDAO):
    table = "t_test_session"
    pk = "session_id"
    columns = (
        "session_id",
        "project_id",
        "session_name",
        "start_time",
        "end_time",
        "status",
        "transport",
        "sample_count",
        "remark",
        "create_time",
        "update_time",
    )
    model_cls = TestSession

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_project(
        self,
        project_id: int,
        status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        sql = ["SELECT * FROM t_test_session WHERE project_id = :pid"]
        params: dict[str, Any] = {"pid": int(project_id)}
        if status:
            sql.append(" AND status = :status")
            params["status"] = str(status)
        sql.append(" ORDER BY start_time DESC, session_id DESC")
        if limit is not None:
            sql.append(" LIMIT :limit")
            params["limit"] = int(limit)
            if offset:
                sql.append(" OFFSET :offset")
                params["offset"] = int(offset)
        return self.db.query_all("".join(sql), params)

    def latest_by_project(self, project_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_test_session WHERE project_id = ? "
            "ORDER BY start_time DESC, session_id DESC LIMIT 1",
            (int(project_id),),
        )

    def latest_running(self, project_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_test_session "
            "WHERE project_id = ? AND status = 'running' "
            "ORDER BY start_time DESC, session_id DESC LIMIT 1",
            (int(project_id),),
        )

    def count_by_project(self, project_id: int) -> int:
        return self.count("project_id = ?", (int(project_id),))

    def summary(self, session_id: int) -> sqlite3.Row | None:
        """会话 + 轨迹统计（v_trace_session_summary）。"""
        return self.db.query_one(
            "SELECT * FROM v_trace_session_summary WHERE session_id = ?",
            (int(session_id),),
        )

    # ------------------------------------------------------------------
    # 写入 / 状态
    # ------------------------------------------------------------------
    def create(
        self,
        project_id: int,
        session_name: str = "",
        start_time: str | None = None,
        **fields: Any,
    ) -> int:
        """新建会话；未指定开始时间时取当前本地时间。"""
        data: dict[str, Any] = {
            "project_id": int(project_id),
            "session_name": str(session_name),
            "start_time": start_time or now_text(),
        }
        data.update(fields)
        return self.insert(data)

    def update_status(
        self,
        session_id: int,
        status: str,
        *,
        end_time: str | None = None,
    ) -> int:
        fields: dict[str, Any] = {"status": status}
        if end_time is not None:
            fields["end_time"] = end_time
        return self.update(int(session_id), **fields)

    def finish(
        self,
        session_id: int,
        *,
        status: str = "finished",
        end_time: str | None = None,
    ) -> int:
        return self.update_status(
            session_id,
            status,
            end_time=end_time or now_text(),
        )

    def set_sample_count(self, session_id: int, sample_count: int) -> int:
        return self.update(int(session_id), sample_count=max(0, int(sample_count)))

    def increment_sample_count(self, session_id: int, delta: int = 1) -> int:
        """轨迹逐条落库时同步会话计数（避免每次全表 COUNT）。"""
        cursor = self.db.execute(
            "UPDATE t_test_session SET sample_count = MAX(0, sample_count + ?), "
            "update_time = ? WHERE session_id = ?",
            (int(delta), now_text(), int(session_id)),
        )
        return int(cursor.rowcount or 0)

    def delete_by_project(self, project_id: int) -> int:
        return self.delete_where("project_id = ?", (int(project_id),))
