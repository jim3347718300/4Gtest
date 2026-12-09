"""工程包（``*.4gproj``）导入 / 导出服务。

一个工程包是一个带版本号的 ZIP，内容约定：

    manifest.json                格式版本、schema 版本、数据统计、文件 SHA-256
    data/project.db              只包含目标工程的 SQLite 子库（保留原主键）
    files/photos/<photo_id>/...  四周照片
    files/maps/<map_id>/...      storage_kind=file 的平面图外链文件
    files/geo/<geo_id>/...       离线地理源文件

设计边界：
    * 导出走 ``DatabaseManager.backup()`` 的只读快照，再在快照里删除其它工程，
      主库不会被修改；
    * 导入永远创建新工程，所有主键 / 外键重新映射，绝不覆盖已有工程；
    * 包内文件先校验 SHA-256 再落盘；导入失败会回滚数据库事务并清理已复制文件；
    * 缺失的附件只警告，不阻断导入，数据库里的路径会指向新工程的预期位置；
    * manifest 不写本机绝对路径，工程包可在不同电脑之间迁移。

English boundary: this service owns package format, integrity checks and ID
remapping. GUI pages only call :meth:`export_project`, :meth:`inspect_package`
and :meth:`import_project`; they never read or write ZIP/SQLite directly.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Mapping

from collector.config import ROOT_DIR
from db.database import SCHEMA_VERSION, DatabaseManager
from db.models import PROJECT_STATUS, label_of, now_text

logger = logging.getLogger(__name__)

ARCHIVE_FORMAT = "4Gtest.project"
ARCHIVE_FORMAT_VERSION = 1
# v6 包没有 t_heatmap_scan（schema v7 新增）；导入时按空表处理，
# 这样旧工程包不会因为程序升级而全部失效。
ARCHIVE_MIN_SCHEMA_VERSION = 6
ARCHIVE_SUFFIX = ".4gproj"
MANIFEST_NAME = "manifest.json"
DATABASE_MEMBER = "data/project.db"

# 一个工程包最多包含的文件数与解压后大小（防止压缩炸弹 / 误选巨型文件）
MAX_ARCHIVE_ENTRIES = 100_000
MAX_EXTRACTED_BYTES = 8 * 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 5 * 1024 * 1024

# 导出工程时必须一并带走的 19 张业务表（视图不复制，新库自带）
PROJECT_TABLES: tuple[str, ...] = (
    "t_project",
    "t_sample_point",
    "t_lte_serving_cell",
    "t_lte_neighbor_cell",
    "t_performance_test",
    "t_voice_call_test",
    "t_rf_event",
    "t_map_layer",
    "t_point_marker",
    "t_map_anchor",
    "t_gnss_sample",
    "t_gnss_satellite",
    "t_point_photo",
    "t_test_session",
    "t_sample_trace",
    "t_site_cell",
    "t_cell_neighbor",
    "t_geo_source",
    "t_heatmap_scan",
)

# 旧包（schema v6）可能缺少的新表；缺失时按 0 行处理。
OPTIONAL_PROJECT_TABLES: frozenset[str] = frozenset({"t_heatmap_scan"})

TABLE_PK: dict[str, str] = {
    "t_project": "project_id",
    "t_sample_point": "point_id",
    "t_lte_serving_cell": "record_id",
    "t_lte_neighbor_cell": "neighbor_id",
    "t_performance_test": "perf_id",
    "t_voice_call_test": "call_id",
    "t_rf_event": "event_id",
    "t_map_layer": "map_id",
    "t_point_marker": "marker_id",
    "t_map_anchor": "anchor_id",
    "t_gnss_sample": "gnss_id",
    "t_gnss_satellite": "sat_id",
    "t_point_photo": "photo_id",
    "t_test_session": "session_id",
    "t_sample_trace": "trace_id",
    "t_site_cell": "site_cell_id",
    "t_cell_neighbor": "neighbor_id",
    "t_geo_source": "geo_id",
    "t_heatmap_scan": "scan_id",
}

# 每张表按工程取数的 WHERE 条件（都只有一个 ? 参数：project_id）
_SCOPE_SQL: dict[str, str] = {
    "t_project": "project_id = ?",
    "t_sample_point": "project_id = ?",
    "t_lte_serving_cell": (
        "point_id IN (SELECT point_id FROM t_sample_point WHERE project_id = ?)"
    ),
    "t_lte_neighbor_cell": (
        "point_id IN (SELECT point_id FROM t_sample_point WHERE project_id = ?)"
    ),
    "t_performance_test": (
        "point_id IN (SELECT point_id FROM t_sample_point WHERE project_id = ?)"
    ),
    "t_voice_call_test": (
        "point_id IN (SELECT point_id FROM t_sample_point WHERE project_id = ?)"
    ),
    "t_rf_event": "project_id = ?",
    "t_map_layer": "project_id = ?",
    "t_point_marker": "map_id IN (SELECT map_id FROM t_map_layer WHERE project_id = ?)",
    "t_map_anchor": "map_id IN (SELECT map_id FROM t_map_layer WHERE project_id = ?)",
    "t_gnss_sample": (
        "point_id IN (SELECT point_id FROM t_sample_point WHERE project_id = ?)"
    ),
    "t_gnss_satellite": (
        "gnss_id IN (SELECT g.gnss_id FROM t_gnss_sample g "
        "JOIN t_sample_point p ON p.point_id = g.point_id WHERE p.project_id = ?)"
    ),
    "t_point_photo": (
        "point_id IN (SELECT point_id FROM t_sample_point WHERE project_id = ?)"
    ),
    "t_test_session": "project_id = ?",
    "t_sample_trace": "project_id = ?",
    "t_site_cell": "project_id = ?",
    "t_cell_neighbor": (
        "site_cell_id IN (SELECT site_cell_id FROM t_site_cell WHERE project_id = ?)"
    ),
    "t_geo_source": "project_id = ?",
    "t_heatmap_scan": "project_id = ?",
}


# 外键字段 -> 父表（导入时按父表 old_id -> new_id 映射）
_FK_PARENTS: dict[str, dict[str, str]] = {
    "t_project": {},
    "t_sample_point": {"project_id": "t_project"},
    "t_lte_serving_cell": {"point_id": "t_sample_point"},
    "t_lte_neighbor_cell": {"point_id": "t_sample_point"},
    "t_performance_test": {"point_id": "t_sample_point"},
    "t_voice_call_test": {"point_id": "t_sample_point"},
    "t_rf_event": {
        "project_id": "t_project",
        "point_id": "t_sample_point",
        "session_id": "t_test_session",
    },
    "t_map_layer": {"project_id": "t_project"},
    "t_point_marker": {"map_id": "t_map_layer", "point_id": "t_sample_point"},
    "t_map_anchor": {"map_id": "t_map_layer"},
    "t_gnss_sample": {"point_id": "t_sample_point"},
    "t_gnss_satellite": {"gnss_id": "t_gnss_sample"},
    "t_point_photo": {"point_id": "t_sample_point"},
    "t_test_session": {"project_id": "t_project"},
    "t_sample_trace": {
        "session_id": "t_test_session",
        "project_id": "t_project",
        "point_id": "t_sample_point",
    },
    "t_site_cell": {"project_id": "t_project"},
    "t_cell_neighbor": {"site_cell_id": "t_site_cell"},
    "t_geo_source": {"project_id": "t_project"},
    "t_heatmap_scan": {"project_id": "t_project", "map_id": "t_map_layer"},
}

_COUNT_LABELS: tuple[tuple[str, str], ...] = (
    ("t_sample_point", "点位"),
    ("t_test_session", "会话"),
    ("t_sample_trace", "轨迹"),
    ("t_point_photo", "照片"),
    ("t_map_layer", "地图"),
    ("t_map_anchor", "配准点"),
    ("t_site_cell", "工参"),
    ("t_cell_neighbor", "邻区"),
    ("t_geo_source", "地理源"),
    ("t_heatmap_scan", "扫图"),
    ("t_rf_event", "事件"),
    ("t_lte_serving_cell", "服务小区采样"),
    ("t_lte_neighbor_cell", "邻区采样"),
    ("t_performance_test", "性能"),
    ("t_voice_call_test", "拨测"),
    ("t_gnss_sample", "定位"),
    ("t_gnss_satellite", "卫星"),
)

_ATTACHMENT_KIND_LABELS = {"photo": "照片", "map": "地图文件", "geo": "地理源文件"}

_BAD_COMPONENT = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)
_REMOTE_PREFIXES = ("http://", "https://", "ftp://", "file://", "data:")

# 轨迹 JSON 中可安全重映射的 ID 字段 -> 父表
_JSON_ID_PARENTS: dict[str, str] = {
    "project_id": "t_project",
    "point_id": "t_sample_point",
    "session_id": "t_test_session",
    "event_id": "t_rf_event",
    "trace_id": "t_sample_trace",
    "record_id": "t_lte_serving_cell",
    "neighbor_id": "t_lte_neighbor_cell",
    "perf_id": "t_performance_test",
    "call_id": "t_voice_call_test",
    "map_id": "t_map_layer",
    "marker_id": "t_point_marker",
    "anchor_id": "t_map_anchor",
    "gnss_id": "t_gnss_sample",
    "sat_id": "t_gnss_satellite",
    "photo_id": "t_point_photo",
    "site_cell_id": "t_site_cell",
    "geo_id": "t_geo_source",
    "scan_id": "t_heatmap_scan",
}


class ProjectArchiveError(Exception):
    """工程包格式、完整性或导入导出失败（提示语可直接展示给用户）。"""


@dataclass(frozen=True)
class ProjectExportResult:
    """一次工程包导出的结果。"""

    path: Path
    project_id: int
    project_no: str
    counts: Mapping[str, int] = field(default_factory=dict)
    file_count: int = 0
    missing_files: tuple[str, ...] = ()
    byte_size: int = 0

    def summary(self) -> str:
        lines = [
            f"工程包已导出：{self.path}",
            f"工程：{self.project_no} · {self.byte_size / 1024 / 1024:.1f} MB · 附件 {self.file_count} 个",
            _counts_text(self.counts),
        ]
        if self.missing_files:
            lines.append(f"缺失附件 {len(self.missing_files)} 个（只警告，工程数据仍已导出）")
        return "\n".join(line for line in lines if line)


@dataclass(frozen=True)
class ProjectPackageInfo:
    """导入前的工程包预览信息（不修改当前数据库）。"""

    path: Path
    project_no: str
    site_name: str
    survey_time: str
    status: str
    exported_at: str
    schema_version: int
    counts: Mapping[str, int] = field(default_factory=dict)
    missing_files: tuple[str, ...] = ()
    suggested_project_no: str = ""
    file_count: int = 0
    byte_size: int = 0

    @property
    def point_count(self) -> int:
        return int(self.counts.get("t_sample_point", 0) or 0)

    def summary(self) -> str:
        lines = [
            f"来源工程：{self.project_no}",
            f"站点：{self.site_name or '—'} · 勘测时间：{self.survey_time or '—'}",
            f"来源状态：{label_of(PROJECT_STATUS, self.status, self.status or '—')} · "
            f"导出时间：{self.exported_at or '—'} · schema v{self.schema_version}",
            _counts_text(self.counts),
        ]
        if self.missing_files:
            lines.append(f"缺失附件 {len(self.missing_files)} 个：")
            lines.extend(f"  · {item}" for item in self.missing_files[:8])
            if len(self.missing_files) > 8:
                lines.append(f"  · …共 {len(self.missing_files)} 个")
        return "\n".join(line for line in lines if line)


@dataclass(frozen=True)
class ProjectImportResult:
    """一次工程包导入的结果。"""

    project_id: int
    project_no: str
    source_project_no: str
    counts: Mapping[str, int] = field(default_factory=dict)
    file_count: int = 0
    missing_files: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def point_count(self) -> int:
        return int(self.counts.get("t_sample_point", 0) or 0)

    def summary(self) -> str:
        lines = [
            f"工程已导入：{self.project_no}（project_id={self.project_id}）",
            f"来源工程：{self.source_project_no} · 新工程不会覆盖原数据",
            _counts_text(self.counts),
        ]
        if self.file_count:
            lines.append(f"已恢复附件 {self.file_count} 个")
        if self.missing_files:
            lines.append(f"缺失附件 {len(self.missing_files)} 个（路径已指向新工程预期位置）")
        extra_warnings = [item for item in self.warnings if item not in self.missing_files]
        if extra_warnings:
            lines.append("提示：")
            lines.extend(f"  · {item}" for item in extra_warnings[:8])
            if len(extra_warnings) > 8:
                lines.append(f"  · …共 {len(extra_warnings)} 条")
        return "\n".join(line for line in lines if line)


@dataclass
class _PreparedPackage:
    """解压并校验后的临时工程包（上下文退出时自动清理）。"""

    root: Path
    manifest: dict[str, Any]
    conn: sqlite3.Connection
    db_path: Path
    project: sqlite3.Row
    counts: dict[str, int]
    missing_files: tuple[str, ...]
    files: dict[str, dict[str, Any]]
    attachments: dict[tuple[str, int], dict[str, Any]]
    source_tables: frozenset[str] = frozenset()

# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------
class ProjectArchiveService:
    """工程包导入 / 导出（数据库 + 照片 + 地图文件 + 地理源文件）。"""

    def __init__(self, db: DatabaseManager, *, root_dir: str | Path | None = None) -> None:
        self.db = db
        self.root_dir = Path(root_dir) if root_dir is not None else ROOT_DIR
        self._column_cache: dict[str, tuple[str, ...]] = {}

    # ------------------------------------------------------------------
    # 导出
    # ------------------------------------------------------------------
    def export_project(self, project_id: int, target: str | Path) -> ProjectExportResult:
        """把整个工程导出为 ``.4gproj`` 文件。"""
        try:
            return self._export_project(int(project_id), Path(target).expanduser())
        except ProjectArchiveError:
            raise
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise ProjectArchiveError(f"导出工程包失败：{exc}") from exc

    def _export_project(self, project_id: int, target: Path) -> ProjectExportResult:
        project = self.db.query_one(
            "SELECT * FROM t_project WHERE project_id = ?", (project_id,)
        )
        if project is None:
            raise ProjectArchiveError(f"工程不存在：project_id={project_id}")

        target_path = (
            target
            if target.suffix.lower() == ARCHIVE_SUFFIX
            else target.with_suffix(ARCHIVE_SUFFIX)
        )
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ProjectArchiveError(f"导出目录不可写：{target_path.parent} -> {exc}") from exc

        # 临时目录与目标放在同一卷，最后用 os.replace 原子替换
        with tempfile.TemporaryDirectory(
            prefix=".4gproj-export-", dir=str(target_path.parent)
        ) as temp_text:
            work = Path(temp_text)
            data_dir = work / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            snapshot = data_dir / "project.db"
            self.db.backup(snapshot)

            conn = sqlite3.connect(str(snapshot))
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA foreign_keys = ON")
                current = conn.execute(
                    "SELECT * FROM t_project WHERE project_id = ?", (project_id,)
                ).fetchone()
                if current is None:
                    raise ProjectArchiveError("导出快照中没有目标工程（工程可能已被删除）")
                # 级联删除其它工程，只保留目标工程及其全部从属数据
                conn.execute("DELETE FROM t_project WHERE project_id <> ?", (project_id,))
                conn.commit()
                conn.execute("PRAGMA journal_mode = DELETE")
                conn.execute("VACUUM")
                integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
                fk_rows = list(conn.execute("PRAGMA foreign_key_check"))
                if integrity.lower() != "ok" or fk_rows:
                    raise ProjectArchiveError(
                        "工程快照校验未通过："
                        f"integrity={integrity}，外键异常 {len(fk_rows)} 行"
                    )
                counts = self._count_rows(conn)
                current = conn.execute(
                    "SELECT * FROM t_project WHERE project_id = ?", (project_id,)
                ).fetchone()
                if current is None:
                    raise ProjectArchiveError("工程快照中缺少工程记录")
                project_no = str(current["project_no"])
                attachments, files, missing = self._bundle_attachments(conn, work)
            finally:
                conn.close()

            for suffix in ("-wal", "-shm"):
                snapshot.with_name(snapshot.name + suffix).unlink(missing_ok=True)

            manifest = {
                "format": ARCHIVE_FORMAT,
                "format_version": ARCHIVE_FORMAT_VERSION,
                "schema_version": SCHEMA_VERSION,
                "created_at": now_text(),
                "project": {
                    "project_no": project_no,
                    "site_name": str(current["site_name"] or ""),
                    "survey_time": str(current["survey_time"] or ""),
                    "status": str(current["status"] or ""),
                },
                "counts": counts,
                "database": {
                    "path": DATABASE_MEMBER,
                    "byte_size": snapshot.stat().st_size,
                    "sha256": _sha256_file(snapshot),
                },
                "files": files,
                "attachments": attachments,
                "missing_files": missing,
            }
            (work / MANIFEST_NAME).write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._write_zip(work, target_path)

        byte_size = int(target_path.stat().st_size)
        missing_text = tuple(_attachment_text(item) for item in missing)
        logger.info(
            "工程包已导出：%s（工程 %s，附件 %s 个，缺失 %s 个）",
            target_path,
            project_no,
            len(files),
            len(missing_text),
        )
        return ProjectExportResult(
            path=target_path,
            project_id=project_id,
            project_no=project_no,
            counts=counts,
            file_count=len(files),
            missing_files=missing_text,
            byte_size=byte_size,
        )

    def _bundle_attachments(
        self, conn: sqlite3.Connection, work: Path
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        attachments: list[dict[str, Any]] = []
        files: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []

        def add(
            kind: str,
            record_id: int,
            raw_path: Any,
            raw_name: Any,
            package_rel: Path,
        ) -> None:
            record_id = int(record_id)
            file_name = _safe_component(
                raw_name or Path(str(raw_path or "")).name, fallback=f"{kind}_{record_id}"
            )
            source = self._source_file(raw_path)
            record: dict[str, Any] = {
                "kind": kind,
                "record_id": record_id,
                "file_name": file_name,
            }
            if source is None or not source.is_file():
                record.update({"missing": True, "package_path": None})
                missing.append(dict(record))
                attachments.append(record)
                return
            destination = work / package_rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copyfile(source, destination)
                digest = _sha256_file(destination)
                size = int(destination.stat().st_size)
            except OSError as exc:
                raise ProjectArchiveError(f"复制附件失败：{source} -> {exc}") from exc
            package_text = package_rel.as_posix()
            record.update(
                {
                    "missing": False,
                    "package_path": package_text,
                    "sha256": digest,
                    "byte_size": size,
                }
            )
            attachments.append(record)
            files.append({"path": package_text, "sha256": digest, "byte_size": size})

        for row in conn.execute(
            "SELECT photo_id, point_id, file_path, file_name FROM t_point_photo "
            "ORDER BY photo_id"
        ):
            name = row["file_name"] or Path(str(row["file_path"] or "")).name
            add(
                "photo",
                int(row["photo_id"]),
                row["file_path"],
                name,
                Path("files") / "photos" / str(int(row["photo_id"]))
                / _safe_component(name, "photo.jpg"),
            )

        for row in conn.execute(
            "SELECT map_id, file_path, original_name FROM t_map_layer "
            "WHERE storage_kind = 'file' ORDER BY map_id"
        ):
            raw_path = row["file_path"]
            if not raw_path or _is_remote_path(raw_path):
                continue
            name = Path(str(raw_path)).name or row["original_name"]
            add(
                "map",
                int(row["map_id"]),
                raw_path,
                name,
                Path("files") / "maps" / str(int(row["map_id"]))
                / _safe_component(name, "map.png"),
            )

        for row in conn.execute(
            "SELECT geo_id, file_path FROM t_geo_source WHERE file_path IS NOT NULL "
            "AND file_path <> '' ORDER BY geo_id"
        ):
            raw_path = row["file_path"]
            if _is_remote_path(raw_path):
                continue
            name = Path(str(raw_path)).name
            add(
                "geo",
                int(row["geo_id"]),
                raw_path,
                name,
                Path("files") / "geo" / str(int(row["geo_id"]))
                / _safe_component(name, "geo.png"),
            )

        return attachments, files, missing

    @staticmethod
    def _write_zip(work: Path, target: Path) -> None:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.stem}-", suffix=".tmp", dir=str(target.parent)
        )
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            with zipfile.ZipFile(
                temp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True
            ) as archive:
                for path in sorted(work.rglob("*")):
                    if path.is_file():
                        archive.write(path, path.relative_to(work).as_posix())
            os.replace(temp_path, target)
        except (OSError, zipfile.BadZipFile) as exc:
            raise ProjectArchiveError(f"写入工程包失败：{exc}") from exc
        finally:
            temp_path.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # 预览
    # ------------------------------------------------------------------
    def inspect_package(self, source: str | Path) -> ProjectPackageInfo:
        """只读预览工程包内容，并给出一个不冲突的建议工程编号。"""
        source_path = Path(source).expanduser()
        try:
            with self._prepared_package(source_path) as package:
                project = package.project
                source_no = str(project["project_no"])
                return ProjectPackageInfo(
                    path=source_path,
                    project_no=source_no,
                    site_name=str(project["site_name"] or ""),
                    survey_time=str(project["survey_time"] or ""),
                    status=str(project["status"] or ""),
                    exported_at=str(package.manifest.get("created_at") or ""),
                    schema_version=int(package.manifest.get("schema_version") or 0),
                    counts=dict(package.counts),
                    missing_files=package.missing_files,
                    suggested_project_no=self._unique_project_no(source_no),
                    file_count=len(package.files),
                    byte_size=source_path.stat().st_size,
                )
        except ProjectArchiveError:
            raise
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise ProjectArchiveError(f"读取工程包失败：{exc}") from exc

    # ------------------------------------------------------------------
    # 导入
    # ------------------------------------------------------------------
    def import_project(
        self, source: str | Path, *, project_no: str | None = None
    ) -> ProjectImportResult:
        """把工程包导入为当前数据库中的一个新工程。"""
        try:
            return self._import_project(Path(source).expanduser(), project_no)
        except ProjectArchiveError:
            raise
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise ProjectArchiveError(f"导入工程包失败：{exc}") from exc


    def _import_project(self, source: Path, project_no: str | None) -> ProjectImportResult:
        with self._prepared_package(source) as package:
            source_no = str(package.project["project_no"])
            new_no = str(project_no or "").strip()
            if not new_no:
                new_no = self._unique_project_no(source_no)

            warnings: list[str] = list(package.missing_files)
            warning_seen = set(warnings)
            written: list[Path] = []
            counts: dict[str, int] = {}

            def warn(message: str) -> None:
                if message and message not in warning_seen:
                    warning_seen.add(message)
                    warnings.append(message)

            try:
                with self.db.transaction() as conn:
                    conflict = conn.execute(
                        "SELECT project_id FROM t_project WHERE project_no = ?",
                        (new_no,),
                    ).fetchone()
                    if conflict is not None:
                        raise ProjectArchiveError(
                            f"工程编号已存在：{new_no}，请修改后再导入"
                        )

                    table_ids: dict[str, dict[int, int]] = {
                        table: {} for table in PROJECT_TABLES
                    }
                    counts["t_project"] = self._insert_table(
                        conn, package, "t_project", table_ids, project_no=new_no
                    )
                    self._insert_table(conn, package, "t_sample_point", table_ids)
                    self._insert_table(conn, package, "t_test_session", table_ids)
                    self._insert_table(conn, package, "t_lte_serving_cell", table_ids)
                    self._insert_table(conn, package, "t_lte_neighbor_cell", table_ids)
                    self._insert_table(conn, package, "t_performance_test", table_ids)
                    self._insert_table(conn, package, "t_voice_call_test", table_ids)
                    self._insert_table(
                        conn,
                        package,
                        "t_map_layer",
                        table_ids,
                        transform=self._map_transform(package, new_no, written, warn),
                    )
                    self._insert_table(conn, package, "t_point_marker", table_ids)
                    self._insert_table(conn, package, "t_map_anchor", table_ids)
                    self._insert_table(conn, package, "t_gnss_sample", table_ids)
                    self._insert_table(conn, package, "t_gnss_satellite", table_ids)
                    self._insert_table(
                        conn,
                        package,
                        "t_point_photo",
                        table_ids,
                        transform=self._photo_transform(
                            conn, package, new_no, written, warn
                        ),
                    )
                    self._insert_table(conn, package, "t_rf_event", table_ids)
                    self._insert_table(conn, package, "t_site_cell", table_ids)
                    self._insert_table(conn, package, "t_cell_neighbor", table_ids)
                    self._insert_table(
                        conn,
                        package,
                        "t_geo_source",
                        table_ids,
                        transform=self._geo_transform(package, new_no, written, warn),
                    )
                    # 轨迹最后插入：JSON 里的 event_id/photo_id 等已全部有映射
                    self._insert_table(
                        conn,
                        package,
                        "t_sample_trace",
                        table_ids,
                        transform=self._trace_transform(table_ids, warn),
                    )
                    self._insert_table(conn, package, "t_heatmap_scan", table_ids)

                    for table in PROJECT_TABLES:
                        counts[table] = len(table_ids[table])
                    new_project_id = table_ids["t_project"][
                        int(package.project["project_id"])
                    ]
            except BaseException:
                self._cleanup_written_files(written)
                raise

            logger.info(
                "工程包已导入：%s -> 新工程 %s（project_id=%s，附件 %s 个）",
                source,
                new_no,
                new_project_id,
                len(written),
            )
            return ProjectImportResult(
                project_id=int(new_project_id),
                project_no=new_no,
                source_project_no=source_no,
                counts=counts,
                file_count=len(written),
                missing_files=package.missing_files,
                warnings=tuple(warnings),
            )



    def _insert_table(
        self,
        conn: sqlite3.Connection,
        package: _PreparedPackage,
        table: str,
        table_ids: dict[str, dict[int, int]],
        *,
        project_no: str | None = None,
        transform: Any | None = None,
    ) -> int:
        """按原主键顺序复制一张表，并记录 old_id -> new_id。"""
        if table not in package.source_tables:
            # v6 包没有 v7 新表：保持空表，不阻断导入。
            return 0
        pk = TABLE_PK[table]
        sql = f"SELECT * FROM {table} WHERE {_SCOPE_SQL[table]} ORDER BY {pk}"
        cursor = package.conn.execute(sql, (int(package.project["project_id"]),))
        count = 0
        for row in cursor:
            data = dict(row)
            old_id = int(data.pop(pk))
            for field_name, parent in _FK_PARENTS[table].items():
                if field_name not in data or data[field_name] is None:
                    continue
                old_value = int(data[field_name])
                parent_map = table_ids[parent]
                if old_value not in parent_map:
                    raise ProjectArchiveError(
                        f"工程包外键异常：{table}.{field_name}={old_value} 找不到父记录"
                    )
                data[field_name] = parent_map[old_value]
            data = self._normalize_status(table, data)
            if project_no is not None:
                data["project_no"] = project_no
            if transform is not None:
                transform(data, old_id, table_ids)
            new_id = self._insert_data(conn, table, data)
            table_ids[table][old_id] = new_id
            count += 1
        return count

    @staticmethod
    def _insert_data(conn: sqlite3.Connection, table: str, data: Mapping[str, Any]) -> int:
        columns = list(data)
        if not columns:
            raise ProjectArchiveError(f"工程包中的 {table} 行为空，无法导入")
        sql = (
            f"INSERT INTO {table} ({', '.join(columns)}) "
            f"VALUES ({', '.join(':' + name for name in columns)})"
        )
        cursor = conn.execute(sql, dict(data))
        return int(cursor.lastrowid or 0)

    @staticmethod
    def _normalize_status(table: str, data: dict[str, Any]) -> dict[str, Any]:
        """导入后不保留“运行中/测试中”的瞬时状态，避免新工程看起来仍在采集。"""
        if table == "t_project" and data.get("status") == "testing":
            data["status"] = "paused"
        elif table == "t_test_session" and data.get("status") == "running":
            data["status"] = "paused"
        elif table == "t_sample_point" and data.get("test_status") == "testing":
            data["test_status"] = "pending"
        return data


    # ------------------------------------------------------------------
    # 附件路径 / 复制
    # ------------------------------------------------------------------
    def _photo_transform(
        self,
        conn: sqlite3.Connection,
        package: _PreparedPackage,
        new_project_no: str,
        written: list[Path],
        warn: Any,
    ):
        def transform(data: dict[str, Any], old_id: int, _ids: dict[str, dict[int, int]]) -> None:
            point_id = int(data["point_id"])
            point = conn.execute(
                "SELECT floor, point_name FROM t_sample_point WHERE point_id = ?",
                (point_id,),
            ).fetchone()
            floor = str(point["floor"] if point is not None else "")
            point_name = str(point["point_name"] if point is not None else "")
            file_name = str(
                data.get("file_name") or Path(str(data.get("file_path") or "")).name or "photo.jpg"
            )
            relative = _photo_relative_path(
                new_project_no, floor, point_id, point_name, file_name
            )
            data["file_path"] = relative.as_posix()
            self._apply_attachment(package, ("photo", old_id), relative, written, warn)

        return transform

    def _map_transform(
        self,
        package: _PreparedPackage,
        new_project_no: str,
        written: list[Path],
        warn: Any,
    ):
        def transform(data: dict[str, Any], old_id: int, _ids: dict[str, dict[int, int]]) -> None:
            if data.get("storage_kind") != "file":
                return
            raw_path = str(data.get("file_path") or "").strip()
            if not raw_path or _is_remote_path(raw_path):
                return
            file_name = Path(raw_path).name or f"map_{old_id}.png"
            relative = _asset_relative_path("map", new_project_no, old_id, file_name)
            data["file_path"] = relative.as_posix()
            self._apply_attachment(package, ("map", old_id), relative, written, warn)

        return transform

    def _geo_transform(
        self,
        package: _PreparedPackage,
        new_project_no: str,
        written: list[Path],
        warn: Any,
    ):
        def transform(data: dict[str, Any], old_id: int, _ids: dict[str, dict[int, int]]) -> None:
            raw_path = str(data.get("file_path") or "").strip()
            if not raw_path or _is_remote_path(raw_path):
                return
            file_name = Path(raw_path).name or f"geo_{old_id}"
            relative = _asset_relative_path("geo", new_project_no, old_id, file_name)
            data["file_path"] = relative.as_posix()
            self._apply_attachment(package, ("geo", old_id), relative, written, warn)

        return transform

    def _apply_attachment(
        self,
        package: _PreparedPackage,
        key: tuple[str, int],
        relative: Path,
        written: list[Path],
        warn: Any,
    ) -> None:
        attachment = package.attachments.get(key)
        kind, record_id = key
        if attachment is None:
            warn(
                f"{_ATTACHMENT_KIND_LABELS.get(kind, kind)} #{record_id} 未打包，"
                f"已保留预期路径：{relative.as_posix()}"
            )
            return
        if attachment.get("missing"):
            return  # 清单里已经列为 missing_files，避免重复提示
        package_path = attachment.get("package_path")
        if not package_path:
            warn(f"{_ATTACHMENT_KIND_LABELS.get(kind, kind)} #{record_id} 缺少包内路径")
            return
        source = package.root / _safe_relative_path(package_path)
        destination = self.root_dir / relative
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        except OSError as exc:
            raise ProjectArchiveError(
                f"恢复{_ATTACHMENT_KIND_LABELS.get(kind, kind)}失败：{source} -> {exc}"
            ) from exc
        written.append(destination)

    def _trace_transform(self, table_ids: dict[str, dict[int, int]], warn: Any):
        json_maps = {
            key: table_ids[parent]
            for key, parent in _JSON_ID_PARENTS.items()
            if parent in table_ids
        }

        def transform(data: dict[str, Any], old_id: int, _ids: dict[str, dict[int, int]]) -> None:
            for field_name in ("neighbors_json", "events_json", "raw_json"):
                value = data.get(field_name)
                if not value:
                    continue
                try:
                    parsed = json.loads(str(value))
                except (TypeError, ValueError):
                    warn(f"轨迹 #{old_id} 的 {field_name} 不是合法 JSON，已保留原文")
                    continue
                data[field_name] = json.dumps(
                    _remap_json_ids(parsed, json_maps), ensure_ascii=False
                )

        return transform

    # ------------------------------------------------------------------
    # 工程编号
    # ------------------------------------------------------------------
    def _unique_project_no(self, base: str) -> str:
        base_no = str(base or "").strip() or "导入工程"
        existing = {
            str(row["project_no"])
            for row in self.db.query_all("SELECT project_no FROM t_project")
        }
        if base_no not in existing:
            return base_no
        index = 1
        while True:
            candidate = f"{base_no}-导入{index}"
            if candidate not in existing:
                return candidate
            index += 1

    # ------------------------------------------------------------------
    # 工程包解析 / 校验
    # ------------------------------------------------------------------
    @contextmanager
    def _prepared_package(self, source: Path) -> Iterator[_PreparedPackage]:
        if not source.is_file():
            raise ProjectArchiveError(f"工程包不存在：{source}")
        with tempfile.TemporaryDirectory(prefix=".4gproj-import-") as temp_text:
            root = Path(temp_text)
            self._extract_zip(source, root)
            manifest = self._read_manifest(root)
            files = self._verify_manifest_files(root, manifest)
            attachments = self._verify_attachments(manifest, files)
            missing = tuple(
                _attachment_text(item) for item in manifest.get("missing_files", [])
            )
            db_path = root / DATABASE_MEMBER
            if not db_path.is_file():
                raise ProjectArchiveError(f"工程包缺少数据库文件：{DATABASE_MEMBER}")
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA query_only = ON")
                conn.execute("PRAGMA foreign_keys = ON")
                project, counts, source_tables = self._verify_source_database(
                    conn, manifest
                )
                yield _PreparedPackage(
                    root=root,
                    manifest=manifest,
                    conn=conn,
                    db_path=db_path,
                    project=project,
                    counts=counts,
                    missing_files=missing,
                    files=files,
                    attachments=attachments,
                    source_tables=source_tables,
                )
            finally:
                conn.close()

    @staticmethod
    def _extract_zip(source: Path, destination: Path) -> None:
        destination_root = destination.resolve()
        seen: set[str] = set()
        try:
            with zipfile.ZipFile(source) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_ARCHIVE_ENTRIES:
                    raise ProjectArchiveError(
                        f"工程包文件数过多（{len(infos)} > {MAX_ARCHIVE_ENTRIES}）"
                    )
                total = sum(max(0, int(info.file_size)) for info in infos)
                if total > MAX_EXTRACTED_BYTES:
                    raise ProjectArchiveError(
                        f"工程包解压后体积过大（{total / 1024 / 1024:.0f} MB）"
                    )
                written_total = 0
                for info in infos:
                    if info.flag_bits & 0x1:
                        raise ProjectArchiveError("工程包包含加密文件，无法导入")
                    if info.is_dir():
                        continue
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == 0o120000:
                        raise ProjectArchiveError("工程包包含符号链接，已拒绝导入")
                    relative = _safe_relative_path(info.filename)
                    target = (destination / relative).resolve()
                    try:
                        target.relative_to(destination_root)
                    except ValueError as exc:
                        raise ProjectArchiveError(
                            f"工程包包含非法路径（Zip Slip）：{info.filename}"
                        ) from exc
                    key = str(target).lower()
                    if key in seen:
                        raise ProjectArchiveError(f"工程包包含重复路径：{info.filename}")
                    seen.add(key)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as reader, target.open("wb") as writer:
                        while True:
                            chunk = reader.read(1024 * 1024)
                            if not chunk:
                                break
                            written_total += len(chunk)
                            if written_total > MAX_EXTRACTED_BYTES:
                                raise ProjectArchiveError(
                                    "工程包解压后实际体积超过安全上限"
                                )
                            writer.write(chunk)
        except ProjectArchiveError:
            raise
        except (OSError, zipfile.BadZipFile) as exc:
            raise ProjectArchiveError(f"工程包不是有效的 ZIP：{source} -> {exc}") from exc



    @staticmethod
    def _read_manifest(root: Path) -> dict[str, Any]:
        path = root / MANIFEST_NAME
        if not path.is_file():
            raise ProjectArchiveError(f"工程包缺少 {MANIFEST_NAME}")
        try:
            if path.stat().st_size > MAX_MANIFEST_BYTES:
                raise ProjectArchiveError(f"{MANIFEST_NAME} 过大")
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except ProjectArchiveError:
            raise
        except (OSError, ValueError) as exc:
            raise ProjectArchiveError(f"{MANIFEST_NAME} 无法解析：{exc}") from exc
        if not isinstance(manifest, dict):
            raise ProjectArchiveError(f"{MANIFEST_NAME} 必须是 JSON 对象")
        if manifest.get("format") != ARCHIVE_FORMAT:
            raise ProjectArchiveError(
                f"不是 4Gtest 工程包（format={manifest.get('format')!r}）"
            )
        if int(manifest.get("format_version") or 0) != ARCHIVE_FORMAT_VERSION:
            raise ProjectArchiveError(
                f"工程包格式版本不支持：{manifest.get('format_version')!r}"
            )
        schema_version = int(manifest.get("schema_version") or 0)
        if not ARCHIVE_MIN_SCHEMA_VERSION <= schema_version <= SCHEMA_VERSION:
            raise ProjectArchiveError(
                f"工程包 schema 版本 {manifest.get('schema_version')!r} 暂不支持："
                f"当前程序可导入 v{ARCHIVE_MIN_SCHEMA_VERSION}~v{SCHEMA_VERSION}"
                "（v6 旧包会自动把新增扫图表按 0 行处理）"
            )
        database = manifest.get("database")
        if not isinstance(database, dict) or database.get("path") != DATABASE_MEMBER:
            raise ProjectArchiveError(f"{MANIFEST_NAME} 的 database 信息不完整")
        if not isinstance(manifest.get("project"), dict):
            raise ProjectArchiveError(f"{MANIFEST_NAME} 缺少 project 信息")
        if not isinstance(manifest.get("counts"), dict):
            raise ProjectArchiveError(f"{MANIFEST_NAME} 缺少 counts 统计")
        if not isinstance(manifest.get("files"), list):
            raise ProjectArchiveError(f"{MANIFEST_NAME} 缺少 files 列表")
        missing_files = manifest.get("missing_files", [])
        if not isinstance(missing_files, list) or any(
            not isinstance(item, dict) for item in missing_files
        ):
            raise ProjectArchiveError(f"{MANIFEST_NAME} 的 missing_files 格式错误")
        return manifest

    def _verify_manifest_files(
        self, root: Path, manifest: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        database = manifest["database"]
        db_path = root / DATABASE_MEMBER
        if not db_path.is_file():
            raise ProjectArchiveError(f"工程包缺少数据库文件：{DATABASE_MEMBER}")
        expected_size = database.get("byte_size")
        if expected_size is not None and int(expected_size) != db_path.stat().st_size:
            raise ProjectArchiveError("工程包数据库大小与 manifest 不一致")
        expected_hash = str(database.get("sha256") or "").lower()
        if not _is_sha256(expected_hash) or _sha256_file(db_path) != expected_hash:
            raise ProjectArchiveError("工程包数据库 SHA-256 校验失败（文件可能损坏或被篡改）")

        files: dict[str, dict[str, Any]] = {}
        for item in manifest.get("files", []):
            if not isinstance(item, dict):
                raise ProjectArchiveError("manifest.files 条目格式错误")
            relative = _safe_relative_path(item.get("path"))
            key = relative.as_posix()
            if key in files:
                raise ProjectArchiveError(f"manifest.files 路径重复：{key}")
            path = root / relative
            if not path.is_file():
                raise ProjectArchiveError(f"工程包缺少清单文件：{key}")
            size = int(
                item.get("byte_size")
                if item.get("byte_size") is not None
                else path.stat().st_size
            )
            if size != path.stat().st_size:
                raise ProjectArchiveError(f"文件大小不匹配：{key}")
            digest = str(item.get("sha256") or "").lower()
            if not _is_sha256(digest) or _sha256_file(path) != digest:
                raise ProjectArchiveError(f"文件 SHA-256 校验失败：{key}")
            files[key] = dict(item)
        return files

    @staticmethod
    def _verify_attachments(
        manifest: dict[str, Any], files: dict[str, dict[str, Any]]
    ) -> dict[tuple[str, int], dict[str, Any]]:
        attachments: dict[tuple[str, int], dict[str, Any]] = {}
        items = manifest.get("attachments", [])
        if not isinstance(items, list):
            raise ProjectArchiveError("manifest.attachments 格式错误")
        for item in items:
            if not isinstance(item, dict):
                raise ProjectArchiveError("manifest.attachments 条目格式错误")
            kind = str(item.get("kind") or "")
            if kind not in _ATTACHMENT_KIND_LABELS:
                raise ProjectArchiveError(f"未知附件类型：{kind!r}")
            try:
                record_id = int(item.get("record_id"))
            except (TypeError, ValueError) as exc:
                raise ProjectArchiveError("附件 record_id 非法") from exc
            key = (kind, record_id)
            if key in attachments:
                raise ProjectArchiveError(f"附件记录重复：{kind} #{record_id}")
            record = dict(item)
            if not record.get("missing"):
                package_path = _safe_relative_path(record.get("package_path")).as_posix()
                if package_path not in files:
                    raise ProjectArchiveError(
                        f"附件未出现在文件清单中：{kind} #{record_id}"
                    )
                expected = files[package_path]
                if str(record.get("sha256") or "").lower() != str(
                    expected.get("sha256") or ""
                ).lower():
                    raise ProjectArchiveError(f"附件哈希与文件清单不一致：{package_path}")
                record["package_path"] = package_path
            attachments[key] = record
        return attachments

    def _verify_source_database(
        self, conn: sqlite3.Connection, manifest: dict[str, Any]
    ) -> tuple[sqlite3.Row, dict[str, int], frozenset[str]]:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if not ARCHIVE_MIN_SCHEMA_VERSION <= version <= SCHEMA_VERSION:
            raise ProjectArchiveError(
                f"工程包数据库 schema v{version} 暂不支持："
                f"当前程序可导入 v{ARCHIVE_MIN_SCHEMA_VERSION}~v{SCHEMA_VERSION}"
            )
        manifest_version = int(manifest.get("schema_version") or 0)
        if manifest_version != version:
            raise ProjectArchiveError(
                f"工程包 manifest schema v{manifest_version} 与数据库 v{version} 不一致"
            )
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        if integrity.lower() != "ok":
            raise ProjectArchiveError(f"工程包数据库完整性校验失败：{integrity}")
        fk_rows = list(conn.execute("PRAGMA foreign_key_check"))
        if fk_rows:
            raise ProjectArchiveError(
                f"工程包数据库存在外键异常（{len(fk_rows)} 行），已拒绝导入"
            )

        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        missing_tables = [
            table
            for table in PROJECT_TABLES
            if table not in tables and table not in OPTIONAL_PROJECT_TABLES
        ]
        if missing_tables:
            raise ProjectArchiveError(
                "工程包数据库缺少表：" + ", ".join(missing_tables)
            )
        for table in PROJECT_TABLES:
            if table not in tables:
                continue
            source_columns = tuple(
                str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")
            )
            if source_columns != self._target_columns(table):
                raise ProjectArchiveError(
                    f"工程包数据库结构不一致：{table} 的列与当前版本不匹配"
                )

        projects = list(conn.execute("SELECT * FROM t_project"))
        if len(projects) != 1:
            raise ProjectArchiveError(
                f"工程包必须只包含一个工程，实际包含 {len(projects)} 个"
            )
        project = projects[0]
        expected_project = manifest.get("project") or {}
        if str(project["project_no"]) != str(expected_project.get("project_no") or ""):
            raise ProjectArchiveError("工程包数据库与 manifest 的工程编号不一致")
        if str(project["site_name"] or "") != str(expected_project.get("site_name") or ""):
            raise ProjectArchiveError("工程包数据库与 manifest 的站点名称不一致")

        counts = self._count_rows(conn, tables)
        expected_counts = manifest.get("counts") or {}
        for table in PROJECT_TABLES:
            raw_expected = expected_counts.get(table)
            try:
                expected = 0 if raw_expected is None else int(raw_expected)
            except (TypeError, ValueError) as exc:
                raise ProjectArchiveError(f"manifest.counts.{table} 非法") from exc
            if expected != counts[table]:
                raise ProjectArchiveError(
                    f"工程包数据统计不一致：{table} 清单 {expected} 行，实际 {counts[table]} 行"
                )
        return project, counts, frozenset(tables)

    def _target_columns(self, table: str) -> tuple[str, ...]:
        cached = self._column_cache.get(table)
        if cached is None:
            cached = tuple(
                str(row["name"])
                for row in self.db.query_all(f"PRAGMA table_info({table})")
            )
            self._column_cache[table] = cached
        return cached

    @staticmethod
    def _count_rows(
        conn: sqlite3.Connection,
        available_tables: Iterable[str] | None = None,
    ) -> dict[str, int]:
        available = None if available_tables is None else set(available_tables)
        counts: dict[str, int] = {}
        for table in PROJECT_TABLES:
            if available is not None and table not in available:
                counts[table] = 0
                continue
            counts[table] = int(
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            )
        return counts

    # ------------------------------------------------------------------
    # 文件路径 / 清理
    # ------------------------------------------------------------------
    def _source_file(self, raw_path: Any) -> Path | None:
        text = str(raw_path or "").strip()
        if not text or _is_remote_path(text):
            return None
        path = Path(text).expanduser()
        return path if path.is_absolute() else self.root_dir / path

    @staticmethod
    def _cleanup_written_files(paths: list[Path]) -> None:
        for path in reversed(paths):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("清理导入失败文件失败：%s -> %s", path, exc)
        directories = {path.parent for path in paths}
        for directory in sorted(
            directories, key=lambda item: len(item.parts), reverse=True
        ):
            try:
                directory.rmdir()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _safe_component(value: Any, fallback: str, *, max_length: int = 100) -> str:
    text = _BAD_COMPONENT.sub("_", str(value or "").strip())
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        text = fallback
    if text.upper() in _WINDOWS_RESERVED_NAMES:
        text = f"_{text}"
    if len(text) > max_length:
        suffix = Path(text).suffix[:16]
        stem = text[: max(1, max_length - len(suffix))].rstrip(" .")
        text = f"{stem}{suffix}" if suffix and not stem.endswith(suffix) else stem
    return text or fallback


def _safe_relative_path(value: Any) -> Path:
    """校验包内相对路径，拒绝绝对路径、盘符和 ``..`` 穿越。"""
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        raise ProjectArchiveError("工程包中存在空路径")
    pure = PurePosixPath(text)
    if pure.is_absolute():
        raise ProjectArchiveError(f"工程包中存在绝对路径：{value}")
    parts = [part for part in pure.parts if part not in ("", ".")]
    if not parts:
        raise ProjectArchiveError(f"工程包中存在空路径：{value}")
    for part in parts:
        if part == ".." or _BAD_COMPONENT.search(part):
            raise ProjectArchiveError(f"工程包中存在非法路径：{value}")
        if part.rstrip(" .") != part:
            raise ProjectArchiveError(f"工程包中存在 Windows 非法路径：{value}")
    return Path(*parts)


def _is_remote_path(value: Any) -> bool:
    return str(value or "").strip().lower().startswith(_REMOTE_PREFIXES)


def _photo_relative_path(
    project_no: str, floor: str, point_id: int, point_name: str, file_name: str
) -> Path:
    return (
        Path("photos")
        / _safe_component(project_no, "未分工程")
        / _safe_component(floor, "未分楼层")
        / f"p{int(point_id)}_{_safe_component(point_name, '点位', max_length=60)}"
        / _safe_component(file_name, "photo.jpg")
    )


def _asset_relative_path(
    kind: str, project_no: str, record_id: int, file_name: str
) -> Path:
    folder = {"map": "map_assets", "geo": "geo_assets"}.get(kind, "assets")
    prefix = {"map": "m", "geo": "g"}.get(kind, "a")
    return (
        Path(folder)
        / _safe_component(project_no, "未分工程")
        / f"{prefix}{int(record_id)}_{_safe_component(file_name, 'file')}"
    )


def _attachment_text(item: Mapping[str, Any]) -> str:
    kind = str(item.get("kind") or "")
    label = _ATTACHMENT_KIND_LABELS.get(kind, kind or "附件")
    record_id = item.get("record_id")
    file_name = str(item.get("file_name") or "")
    suffix = f" {file_name}" if file_name else ""
    return f"{label} #{record_id}{suffix}".strip()


def _counts_text(counts: Mapping[str, int]) -> str:
    parts = [
        f"{label} {int(counts.get(table, 0) or 0)}"
        for table, label in _COUNT_LABELS
        if int(counts.get(table, 0) or 0) > 0
    ]
    return " · ".join(parts) if parts else "无业务数据"


def _remap_json_ids(value: Any, mappings: Mapping[str, Mapping[int, int]]) -> Any:
    """递归重映射 JSON 中的已知 ID 字段；未知键和字符串保持原样。"""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if (
                isinstance(item, int)
                and not isinstance(item, bool)
                and key in mappings
                and item in mappings[key]
            ):
                result[key] = mappings[key][item]
            else:
                result[key] = _remap_json_ids(item, mappings)
        return result
    if isinstance(value, list):
        return [_remap_json_ids(item, mappings) for item in value]
    return value


def _is_sha256(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{64}", value or ""))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
