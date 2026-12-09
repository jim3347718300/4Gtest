"""数据库维护：备份 / 还原 / 清理历史工程 / 整理文件。

界面上的「数据库维护」卡片全部走这里：
    * 备份用 SQLite 在线备份接口（采集写库时也能备，不会拿到半截事务）；
    * 还原前自动留一份 `*.before-restore-时间戳` 安全副本，校验失败不动原库；
    * 清理只删指定状态（默认仅「已归档」）且早于 N 天的工程，删除前先统计级联行数。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from db.database import DatabaseManager
from db.dao.project_dao import ProjectDAO
from db.dao.rf_event_dao import RfEventDAO
from db.dao.sample_point_dao import SamplePointDAO
from db.dao.serving_cell_dao import ServingCellDAO
from db.models import PROJECT_STATUS, TIME_FORMAT, ensure_member


@dataclass(frozen=True)
class DatabaseInfo:
    """界面「数据库维护」区域展示的只读信息。"""

    path: Path | None
    exists: bool
    size_bytes: int
    schema_version: int
    project_total: int
    project_by_status: dict[str, int]
    point_total: int
    serving_total: int
    event_total: int

    @property
    def size_text(self) -> str:
        size = float(self.size_bytes)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024.0
        return f"{size:.1f} GB"

    def summary(self) -> str:
        return (
            f"工程 {self.project_total} 个（已完成 "
            f"{self.project_by_status.get('completed', 0)} / 归档 "
            f"{self.project_by_status.get('archived', 0)}），点位 {self.point_total} 个，"
            f"射频记录 {self.serving_total} 条，事件 {self.event_total} 条，文件 {self.size_text}"
        )


@dataclass(frozen=True)
class CleanupResult:
    """历史数据清理结果（dry_run=True 时只统计不删除）。"""

    statuses: tuple[str, ...]
    before: str | None
    projects: int
    points: int
    serving: int
    neighbors: int
    events: int
    dry_run: bool

    def summary(self) -> str:
        action = "将删除" if self.dry_run else "已删除"
        cond = "、".join(PROJECT_STATUS.get(code, code) for code in self.statuses)
        when = f"（更新时间早于 {self.before}）" if self.before else ""
        return (
            f"{action} {self.projects} 个「{cond}」工程{when}，"
            f"连带点位 {self.points} 个、射频记录 {self.serving} 条、"
            f"邻区 {self.neighbors} 条、事件 {self.events} 条"
        )



class MaintenanceService:
    """数据库生命周期维护（备份 / 还原 / 清理 / 整理）。"""

    def __init__(self, db: DatabaseManager, *, backup_dir: str | Path | None = None) -> None:
        self.db = db
        self.project_dao = ProjectDAO(db)
        self.point_dao = SamplePointDAO(db)
        self.serving_dao = ServingCellDAO(db)
        self.event_dao = RfEventDAO(db)
        if backup_dir is None:
            base = Path(db.db_path).parent if db.db_path else Path.cwd()
            backup_dir = base / "backups"
        self.backup_dir = Path(backup_dir).expanduser().resolve()

    # ------------------------------------------------------------------
    # 信息
    # ------------------------------------------------------------------
    def info(self) -> DatabaseInfo:
        path = Path(self.db.db_path) if self.db.db_path else None
        exists = bool(path and path.is_file())
        size = path.stat().st_size if exists and path is not None else 0
        stats = self.project_dao.count_by_status()
        return DatabaseInfo(
            path=path,
            exists=exists,
            size_bytes=int(size),
            schema_version=self.db.schema_version,
            project_total=sum(stats.values()),
            project_by_status=stats,
            point_total=self.point_dao.count(),
            serving_total=self.serving_dao.count(),
            event_total=self.event_dao.count(),
        )

    # ------------------------------------------------------------------
    # 备份 / 还原
    # ------------------------------------------------------------------
    def default_backup_name(self) -> str:
        return f"survey_data-{time.strftime('%Y%m%d-%H%M%S')}.db"

    def backup(self, target: str | Path | None = None) -> Path:
        """在线备份到指定文件；不指定时写到 backups/survey_data-时间戳.db。"""
        if target is None:
            target_path = self.backup_dir / self.default_backup_name()
        else:
            target_path = Path(target).expanduser().resolve()
            if target_path.is_dir():
                target_path = target_path / self.default_backup_name()
        return self.db.backup(target_path)

    def restore(self, source: str | Path, *, safety_copy: bool = True) -> Path | None:
        return self.db.restore(source, safety_copy=safety_copy)

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------
    def plan_cleanup(
        self,
        *,
        statuses: tuple[str, ...] = ("archived",),
        older_than_days: int | None = None,
    ) -> CleanupResult:
        """统计待清理数据（不写库），界面先展示再让用户确认。"""
        before = self._before_text(older_than_days)
        checked = self._check_statuses(statuses)
        ids = self.project_dao.ids_by_status(checked, before)
        counts = self.project_dao.cascade_counts(ids)
        return CleanupResult(
            statuses=checked,
            before=before,
            projects=len(ids),
            points=counts["points"],
            serving=counts["serving"],
            neighbors=counts["neighbors"],
            events=counts["events"],
            dry_run=True,
        )

    def cleanup(
        self,
        *,
        statuses: tuple[str, ...] = ("archived",),
        older_than_days: int | None = None,
        dry_run: bool = False,
    ) -> CleanupResult:
        """删除指定状态（可选早于 N 天）的工程，外键级联清理从属数据。"""
        plan = self.plan_cleanup(statuses=statuses, older_than_days=older_than_days)
        if dry_run or plan.projects == 0:
            return plan
        with self.db.transaction():
            deleted = self.project_dao.delete_by_status(plan.statuses, plan.before)
        return CleanupResult(
            statuses=plan.statuses,
            before=plan.before,
            projects=int(deleted),
            points=plan.points,
            serving=plan.serving,
            neighbors=plan.neighbors,
            events=plan.events,
            dry_run=False,
        )

    def vacuum(self) -> None:
        self.db.vacuum()

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    @staticmethod
    def _check_statuses(statuses: tuple[str, ...]) -> tuple[str, ...]:
        clean = tuple(dict.fromkeys(str(code) for code in statuses))
        if not clean:
            raise ValueError("请至少选择一种要清理的工程状态")
        for code in clean:
            ensure_member(PROJECT_STATUS, code, "status")
        if "testing" in clean:
            raise ValueError("不允许清理「测试中」的工程，请先暂停或完成")
        return clean

    @staticmethod
    def _before_text(older_than_days: int | None) -> str | None:
        if older_than_days is None:
            return None
        days = int(older_than_days)
        if days < 0:
            raise ValueError("保留天数不能为负数")
        return (datetime.now() - timedelta(days=days)).strftime(TIME_FORMAT)
