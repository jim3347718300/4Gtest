"""工程业务层：建工程、导入采样点、进度统计、状态机流转。

业务规则集中在这里，DAO 只负责 SQL，界面层不直接碰 DAO 之外的东西。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Mapping

from db.database import DatabaseManager
from db.dao.project_dao import ProjectDAO
from db.dao.sample_point_dao import SamplePointDAO
from db.exceptions import RecordNotFoundError
from db.models import (
    OPERATOR,
    POINT_STATUS,
    POINT_TYPE,
    PROJECT_STATUS,
    PROJECT_STATUS_FLOW,
    Project,
    SamplePoint,
    ensure_member,
    label_of,
    now_text,
)

# 允许通过 update_project 修改的列（status 只能走状态机）
_UPDATABLE_FIELDS = frozenset(
    {"project_no", "survey_time", "site_name", "tester", "test_device", "operator", "test_spec"}
)


class ProjectService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.project_dao = ProjectDAO(db)
        self.point_dao = SamplePointDAO(db)

    # ------------------------------------------------------------------
    # 工程
    # ------------------------------------------------------------------
    def create_project(self, project: Project | Mapping[str, Any]) -> int:
        data = project.to_params() if isinstance(project, Project) else dict(project)
        project_no = str(data.get("project_no") or "").strip()
        site_name = str(data.get("site_name") or "").strip()
        if not project_no:
            raise ValueError("工程编号不能为空")
        if not site_name:
            raise ValueError("站点名称不能为空")
        data["project_no"] = project_no
        data["site_name"] = site_name
        data["survey_time"] = str(data.get("survey_time") or now_text())
        if data.get("operator"):
            ensure_member(OPERATOR, data["operator"], "operator")
        data["status"] = ensure_member(PROJECT_STATUS, data.get("status") or "draft", "status")
        data.pop("create_time", None)
        data.pop("update_time", None)
        if data.get("test_spec") is None:
            data["test_spec"] = "室内分布工程勘测表2"
        return self.project_dao.insert(data)

    def update_project(self, project_id: int, **fields: Any) -> int:
        invalid = set(fields) - _UPDATABLE_FIELDS
        if invalid:
            raise ValueError(f"不允许修改的字段：{sorted(invalid)}（状态请用 transition_status）")
        if "operator" in fields and fields["operator"]:
            ensure_member(OPERATOR, fields["operator"], "operator")
        if "project_no" in fields:
            project_no = str(fields["project_no"] or "").strip()
            if not project_no:
                raise ValueError("工程编号不能为空")
            fields["project_no"] = project_no
        self.require_project(project_id)
        return self.project_dao.update(project_id, **fields)

    def transition_status(self, project_id: int, target: str) -> int:
        """按状态机变更工程状态，非法流转直接拒绝。"""
        ensure_member(PROJECT_STATUS, target, "status")
        row = self.require_project(project_id)
        current = str(row["status"])
        if current == target:
            return 0
        if target not in PROJECT_STATUS_FLOW[current]:
            raise ValueError(
                f"工程状态不允许从「{label_of(PROJECT_STATUS, current)}」"
                f"变更为「{label_of(PROJECT_STATUS, target)}」"
            )
        return self.project_dao.update(project_id, status=target, update_time=now_text())

    def start_testing(self, project_id: int) -> int:
        return self.transition_status(project_id, "testing")

    def pause_testing(self, project_id: int) -> int:
        return self.transition_status(project_id, "paused")

    def complete_project(self, project_id: int) -> int:
        return self.transition_status(project_id, "completed")

    def archive_project(self, project_id: int) -> int:
        return self.transition_status(project_id, "archived")

    def require_project(self, project_id: int) -> sqlite3.Row:
        row = self.project_dao.get(project_id)
        if row is None:
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")
        return row

    def get_project(self, project_id: int) -> sqlite3.Row | None:
        return self.project_dao.get(project_id)

    def list_projects(
        self,
        status: str | None = None,
        keyword: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        if status:
            ensure_member(PROJECT_STATUS, status, "status")
        return self.project_dao.list_projects(status=status, keyword=keyword, limit=limit, offset=offset)

    def delete_project(self, project_id: int) -> int:
        self.require_project(project_id)
        with self.db.transaction():
            return self.project_dao.delete(project_id)

    # ------------------------------------------------------------------
    # 采样点
    # ------------------------------------------------------------------
    def add_points(
        self,
        project_id: int,
        points: Iterable[SamplePoint | Mapping[str, Any]],
    ) -> int:
        """批量导入采样点：整个批次一个事务，任一行冲突则全部回滚。"""
        project = self.require_project(project_id)
        if project["status"] in ("completed", "archived"):
            raise ValueError("工程已完成或归档，不能再添加采样点")
        rows: list[dict[str, Any]] = []
        for index, item in enumerate(points, start=1):
            data = item.to_params() if isinstance(item, SamplePoint) else dict(item)
            data.pop("point_id", None)
            point_name = str(data.get("point_name") or "").strip()
            if not point_name:
                raise ValueError(f"第 {index} 个采样点缺少点位名称")
            data["point_name"] = point_name
            data["project_id"] = project_id
            data["floor"] = str(data.get("floor") or "").strip()
            data["point_type"] = ensure_member(
                POINT_TYPE, data.get("point_type") or "indoor", "point_type"
            )
            data["test_status"] = ensure_member(
                POINT_STATUS, data.get("test_status") or "pending", "test_status"
            )
            rows.append(data)
        if not rows:
            return 0
        with self.db.transaction():
            inserted = self.point_dao.insert_many(rows)
            self.project_dao.touch(project_id)
        return inserted

    def import_points(self, project_id: int, rows: Iterable[Mapping[str, Any]]) -> int:
        """从勘测表/CSV 解析出的字典行导入点位（字段名与表列名一致）。"""
        return self.add_points(project_id, rows)

    def list_points(
        self,
        project_id: int,
        floor: str | None = None,
        status: str | None = None,
    ) -> list[sqlite3.Row]:
        if status:
            ensure_member(POINT_STATUS, status, "status")
        return self.point_dao.list_by_project(project_id, floor=floor, status=status)

    def set_point_status(self, point_id: int, status: str) -> int:
        ensure_member(POINT_STATUS, status, "test_status")
        if self.point_dao.get(point_id) is None:
            raise RecordNotFoundError(f"采样点不存在：point_id={point_id}")
        return self.point_dao.update_status(point_id, status)

    def progress(self, project_id: int) -> dict[str, Any]:
        stats = self.point_dao.stats(project_id)
        total = stats.get("total", 0)
        stats["percent"] = round(stats.get("done", 0) * 100.0 / total, 1) if total else 0.0
        return stats

    def resume_point(self, project_id: int) -> sqlite3.Row | None:
        """断点续测入口：清理残留 testing 状态，返回下一个待测/失败点位。"""
        self.require_project(project_id)
        with self.db.transaction():
            self.point_dao.reset_testing_to_pending(project_id)
        return self.point_dao.get_next_pending(project_id)

