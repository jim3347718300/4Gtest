"""工程表 t_project 的 DAO。"""

from __future__ import annotations

import sqlite3
from typing import Any, Sequence

from db.dao.base_dao import BaseDAO
from db.models import Project, now_text


class ProjectDAO(BaseDAO):
    table = "t_project"
    pk = "project_id"
    columns = (
        "project_id",
        "project_no",
        "survey_time",
        "site_name",
        "tester",
        "test_device",
        "operator",
        "test_spec",
        "create_time",
        "update_time",
        "status",
    )
    model_cls = Project

    def get_by_no(self, project_no: str) -> sqlite3.Row | None:
        return self.db.query_one("SELECT * FROM t_project WHERE project_no = ?", (project_no,))

    def list_projects(
        self,
        status: str | None = None,
        keyword: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        """工程列表（附带点位数/已完成数，供界面列表直接展示）。"""
        sql = [
            "SELECT pj.*, ",
            "(SELECT COUNT(*) FROM t_sample_point p WHERE p.project_id = pj.project_id) AS point_total, ",
            "(SELECT COUNT(*) FROM t_sample_point p WHERE p.project_id = pj.project_id "
            " AND p.test_status = 'done') AS point_done ",
            "FROM t_project pj WHERE 1 = 1",
        ]
        params: list[Any] = []
        if status:
            sql.append(" AND pj.status = ?")
            params.append(status)
        if keyword:
            sql.append(" AND (pj.project_no LIKE ? OR pj.site_name LIKE ?)")
            like = f"%{keyword}%"
            params.extend([like, like])
        sql.append(" ORDER BY pj.project_id DESC")
        if limit is not None:
            sql.append(" LIMIT ?")
            params.append(int(limit))
            if offset:
                sql.append(" OFFSET ?")
                params.append(int(offset))
        return self.db.query_all("".join(sql), tuple(params))

    def update_status(self, project_id: int, status: str) -> int:
        return self.update(project_id, status=status)

    def touch(self, project_id: int) -> int:
        """刷新工程更新时间（采集进度变化时调用）。"""
        return self.update(project_id, update_time=now_text())

    def count_by_status(self) -> dict[str, int]:
        rows = self.db.query_all(
            "SELECT status, COUNT(*) AS cnt FROM t_project GROUP BY status ORDER BY status"
        )
        return {row["status"]: int(row["cnt"]) for row in rows}

    # ------------------------------------------------------------------
    # 历史数据清理（数据库维护）
    # ------------------------------------------------------------------
    @staticmethod
    def _status_clause(statuses: Sequence[str]) -> tuple[str, list[Any]]:
        clean = [str(status) for status in statuses]
        if not clean:
            raise ValueError("清理条件至少要指定一种工程状态")
        return f"status IN ({', '.join('?' for _ in clean)})", clean

    def ids_by_status(self, statuses: Sequence[str], before: str | None = None) -> list[int]:
        clause, params = self._status_clause(statuses)
        sql = f"SELECT project_id FROM t_project WHERE {clause}"
        if before:
            sql += " AND update_time < ?"
            params.append(str(before))
        sql += " ORDER BY project_id"
        return [int(row["project_id"]) for row in self.db.query_all(sql, tuple(params))]

    def cascade_counts(self, project_ids: Sequence[int]) -> dict[str, int]:
        """统计删除一批工程会连带删掉的从属数据行数。"""
        ids = [int(value) for value in project_ids]
        if not ids:
            return {"points": 0, "serving": 0, "neighbors": 0, "events": 0}
        marks = ", ".join("?" for _ in ids)
        row = self.db.query_one(
            f"""
            SELECT
                (SELECT COUNT(*) FROM t_sample_point WHERE project_id IN ({marks}))          AS points,
                (SELECT COUNT(*) FROM t_lte_serving_cell s
                   JOIN t_sample_point p ON p.point_id = s.point_id
                  WHERE p.project_id IN ({marks}))                                            AS serving,
                (SELECT COUNT(*) FROM t_lte_neighbor_cell n
                   JOIN t_sample_point p ON p.point_id = n.point_id
                  WHERE p.project_id IN ({marks}))                                            AS neighbors,
                (SELECT COUNT(*) FROM t_rf_event WHERE project_id IN ({marks}))              AS events
            """,
            tuple(ids) * 4,
        )
        if row is None:  # pragma: no cover - 聚合查询必然返回一行
            return {"points": 0, "serving": 0, "neighbors": 0, "events": 0}
        return {key: int(row[key]) for key in row.keys()}

    def delete_by_status(self, statuses: Sequence[str], before: str | None = None) -> int:
        """按状态（可选时间下限）批量删除工程；从属数据由外键级联删除。"""
        clause, params = self._status_clause(statuses)
        sql = f"DELETE FROM t_project WHERE {clause}"
        if before:
            sql += " AND update_time < ?"
            params.append(str(before))
        cursor = self.db.execute(sql, tuple(params))
        return int(cursor.rowcount or 0)

    def all_ids(self) -> list[int]:
        rows = self.db.query_all("SELECT project_id FROM t_project ORDER BY project_id")
        return [int(row["project_id"]) for row in rows]

    def search(
        self,
        keyword: str | None = None,
        order_by: str = "project_id DESC",
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        params: Sequence[Any] = ()
        where = None
        if keyword:
            where = "project_no LIKE :kw OR site_name LIKE :kw"
            params = {"kw": f"%{keyword}%"}
        return self.find(where=where, params=params, order_by=order_by, limit=limit, offset=offset)
