"""采样点表 t_sample_point 的 DAO（含断点续测查询）。"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Mapping, Sequence

from db.dao.base_dao import BaseDAO
from db.models import SamplePoint


class SamplePointDAO(BaseDAO):
    table = "t_sample_point"
    pk = "point_id"
    columns = (
        "point_id",
        "project_id",
        "floor",
        "point_name",
        "point_type",
        "location_desc",
        "remark",
        "test_status",
    )
    model_cls = SamplePoint

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_project(
        self,
        project_id: int,
        floor: str | None = None,
        status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        # 点位列表要显示「物理 GPS 坐标」：LEFT JOIN v_point_gnss（每点最新一条定位）。
        # 坐标的唯一来源仍是 t_gnss_sample，采样点表不重复存经纬度，避免两份数据不一致。
        # 四周照片同理只读汇总视图 v_point_photo（0~4 张），不把图片本体塞进点位表。
        sql = [
            "SELECT p.*, g.gnss_latitude, g.gnss_longitude, g.gnss_sample_time, "
            "g.gnss_accuracy, g.satellite_count AS gnss_satellite_count, "
            "ph.photo_count, ph.last_captured_at AS photo_last_time "
            "FROM t_sample_point p "
            "LEFT JOIN v_point_gnss g ON g.point_id = p.point_id "
            "LEFT JOIN v_point_photo ph ON ph.point_id = p.point_id "
            "WHERE p.project_id = :pid"
        ]
        params: dict[str, Any] = {"pid": project_id}
        if floor is not None:
            sql.append(" AND p.floor = :floor")
            params["floor"] = floor
        if status:
            sql.append(" AND p.test_status = :status")
            params["status"] = status
        sql.append(" ORDER BY p.point_id")
        if limit is not None:
            sql.append(" LIMIT :limit")
            params["limit"] = int(limit)
            if offset:
                sql.append(" OFFSET :offset")
                params["offset"] = int(offset)
        return self.db.query_all("".join(sql), params)

    def get_by_name(self, project_id: int, floor: str, point_name: str) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_sample_point "
            "WHERE project_id = ? AND floor = ? AND point_name = ?",
            (project_id, floor, point_name),
        )

    def get_next_pending(self, project_id: int) -> sqlite3.Row | None:
        """断点续测：取第一条待测/上次失败的点位（按导入顺序）。"""
        return self.db.query_one(
            "SELECT * FROM t_sample_point "
            "WHERE project_id = ? AND test_status IN ('pending','failed') "
            "ORDER BY point_id LIMIT 1",
            (project_id,),
        )

    def floor_list(self, project_id: int) -> list[str]:
        rows = self.db.query_all(
            "SELECT DISTINCT floor FROM t_sample_point "
            "WHERE project_id = ? ORDER BY floor COLLATE NOCASE",
            (project_id,),
        )
        return [str(row["floor"]) for row in rows]

    def stats(self, project_id: int, floor: str | None = None) -> dict[str, int]:
        """工程/楼层点位进度；``floor`` 为空时统计整个工程。"""
        sql = """
            SELECT COUNT(*)                                                      AS total,
                   COALESCE(SUM(CASE WHEN test_status = 'done'    THEN 1 ELSE 0 END), 0) AS done,
                   COALESCE(SUM(CASE WHEN test_status = 'pending' THEN 1 ELSE 0 END), 0) AS pending,
                   COALESCE(SUM(CASE WHEN test_status = 'testing' THEN 1 ELSE 0 END), 0) AS testing,
                   COALESCE(SUM(CASE WHEN test_status = 'failed'  THEN 1 ELSE 0 END), 0) AS failed,
                   COALESCE(SUM(CASE WHEN test_status = 'skipped' THEN 1 ELSE 0 END), 0) AS skipped
              FROM t_sample_point
             WHERE project_id = ?
        """
        params: list[Any] = [project_id]
        if floor is not None:
            sql += " AND floor = ?"
            params.append(floor)
        row = self.db.query_one(sql, tuple(params))
        if row is None:  # pragma: no cover - 聚合查询必然返回一行
            return {"total": 0, "done": 0, "pending": 0, "testing": 0, "failed": 0, "skipped": 0}
        return {key: int(row[key]) for key in row.keys()}

    def count_by_project(self, project_id: int) -> int:
        return self.count("project_id = ?", (project_id,))

    # ------------------------------------------------------------------
    # 状态更新
    # ------------------------------------------------------------------
    def update_status(self, point_id: int, status: str) -> int:
        return self.update(point_id, test_status=status)

    def mark_done(self, point_id: int) -> int:
        return self.update_status(point_id, "done")

    def mark_failed(self, point_id: int) -> int:
        return self.update_status(point_id, "failed")

    def mark_skipped(self, point_id: int) -> int:
        return self.update_status(point_id, "skipped")

    def reset_testing_to_pending(self, project_id: int) -> int:
        """软件异常退出后，把残留的 testing 状态复位，便于续测。"""
        cursor = self.db.execute(
            "UPDATE t_sample_point SET test_status = 'pending' "
            "WHERE project_id = ? AND test_status = 'testing'",
            (project_id,),
        )
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------------
    # 批量初始化（楼层模板导入）
    # ------------------------------------------------------------------
    def insert_many_ignore(
        self,
        rows: Iterable[Mapping[str, Any]],
        columns: Sequence[str] = ("project_id", "floor", "point_name", "point_type",
                                  "location_desc", "remark", "test_status"),
    ) -> int:
        """批量插入，命中 UNIQUE(project_id, floor, point_name) 的行直接跳过。

        批量初始化点位要求可重复执行（现场会反复点「初始化」），
        因此这里用 INSERT OR IGNORE 而不是 insert_many 的整批回滚。
        """
        prepared = [dict(row) for row in rows]
        if not prepared:
            return 0
        self._ensure_columns(columns)
        params = [{c: row.get(c) for c in columns} for row in prepared]
        sql = (
            f"INSERT OR IGNORE INTO {self.table} ({', '.join(columns)}) "
            f"VALUES ({', '.join(':' + c for c in columns)})"
        )
        try:
            cursor = self.db.executemany(sql, params)
        except sqlite3.IntegrityError as exc:  # pragma: no cover - OR IGNORE 下几乎不会触发
            raise self._translate_integrity(exc) from exc
        return int(cursor.rowcount or 0)

    def existing_names(self, project_id: int, floor: str | None = None) -> set[str]:
        sql = "SELECT point_name FROM t_sample_point WHERE project_id = ?"
        params: list[Any] = [project_id]
        if floor is not None:
            sql += " AND floor = ?"
            params.append(floor)
        return {str(row["point_name"]) for row in self.db.query_all(sql, tuple(params))}

    def floor_stats(self, project_id: int) -> list[sqlite3.Row]:
        """每层点位数 / 已完成数（采样点配置页的楼层进度）。"""
        return self.db.query_all(
            """
            SELECT floor,
                   COUNT(*)                                                      AS total,
                   COALESCE(SUM(CASE WHEN test_status = 'done' THEN 1 ELSE 0 END), 0) AS done
              FROM t_sample_point
             WHERE project_id = ?
             GROUP BY floor
             ORDER BY floor COLLATE NOCASE
            """,
            (project_id,),
        )

    # ------------------------------------------------------------------
    # 删除
    # ------------------------------------------------------------------
    def delete_by_project(self, project_id: int) -> int:
        return self.delete_where("project_id = ?", (project_id,))
