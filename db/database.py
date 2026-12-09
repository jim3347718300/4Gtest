"""SQLite 连接管理与事务控制。

设计要点：
* 数据库文件放在软件数据目录（源码根目录 / exe 所在目录的 survey_data.db），是唯一可信数据源；
* 每个线程一条连接（WAL 支持多读单写），进程内写操作由 RLock 串行化；
* isolation_level=None，事务完全显式（BEGIN IMMEDIATE / COMMIT / ROLLBACK），
  避免 Python 隐式事务造成 SQLITE_BUSY_SNAPSHOT；
* 建库脚本从只读资源目录读取，打包后位于 ``_internal/db/schema.sql``；
* schema 版本记录在 PRAGMA user_version，不额外占用业务表。
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from app_paths import data_dir, resource_dir
from db import migrations
from db.exceptions import DatabaseError, SchemaVersionError

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 5
DB_FILENAME = "survey_data.db"
_LOCK_RETRIES = 3
_RETRY_DELAYS = (0.05, 0.15, 0.4)


def schema_path() -> Path:
    """返回建库脚本路径：源码 ``db/schema.sql`` / 打包 ``_internal/db/schema.sql``。"""
    return resource_dir() / "db" / "schema.sql"


# 每条连接都必须应用（journal_mode / foreign_keys 均为连接级设置）
_DEFAULT_PRAGMAS = (
    "PRAGMA foreign_keys = ON",
    "PRAGMA journal_mode = WAL",
    "PRAGMA synchronous = NORMAL",
    "PRAGMA busy_timeout = 5000",
    "PRAGMA temp_store = MEMORY",
    "PRAGMA cache_size = -8000",
    "PRAGMA wal_autocheckpoint = 1000",
)


def default_db_path() -> Path:
    """软件数据目录下的数据库文件（打包后取 exe 所在目录）。"""
    return data_dir() / DB_FILENAME


class DatabaseManager:
    """连接池（每线程一条）+ 事务上下文 + 建库/迁移 + 备份。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            self._db_path: Path | None = default_db_path()
        elif str(db_path) == ":memory:":
            self._db_path = None  # 单线程内存库，仅用于临时场景
        else:
            self._db_path = Path(db_path).expanduser().resolve()
        self._lock = threading.RLock()
        self._local = threading.local()
        self._conns: dict[int, sqlite3.Connection] = {}
        self._initialized = False

    # ------------------------------------------------------------------
    # 路径与连接
    # ------------------------------------------------------------------
    @property
    def db_path(self) -> Path | None:
        return self._db_path

    @property
    def schema_version(self) -> int:
        return int(self.query_scalar("PRAGMA user_version") or 0)

    def connect(self) -> sqlite3.Connection:
        with self._lock:
            conn = self._conns.get(threading.get_ident())
            if conn is not None:
                return conn
            if self._db_path is None:
                target = ":memory:"
            else:
                try:
                    self._db_path.parent.mkdir(parents=True, exist_ok=True)
                    target = str(self._db_path)
                except OSError as exc:
                    raise DatabaseError(f"数据库目录不可写：{self._db_path.parent} -> {exc}") from exc
            try:
                conn = sqlite3.connect(
                    target,
                    timeout=5.0,
                    isolation_level=None,
                    check_same_thread=False,
                )
            except sqlite3.Error as exc:
                raise DatabaseError(f"打开数据库失败：{target} -> {exc}") from exc
            conn.row_factory = sqlite3.Row
            self._apply_pragmas(conn)
            self._conns[threading.get_ident()] = conn
            return conn

    @staticmethod
    def _apply_pragmas(conn: sqlite3.Connection) -> None:
        for pragma in _DEFAULT_PRAGMAS:
            try:
                conn.execute(pragma).fetchone()
            except sqlite3.Error as exc:
                raise DatabaseError(f"设置 PRAGMA 失败：{pragma} -> {exc}") from exc

    # ------------------------------------------------------------------
    # 建库 / 版本
    # ------------------------------------------------------------------
    def init(self) -> "DatabaseManager":
        """创建/升级数据库结构，可重复调用（幂等）。

        * 新库（user_version = 0）：执行 schema.sql（当前完整结构）；
        * 老库：先在线备份，再按 db/migrations.py 逐步升级；
        * 升级失败整步回滚，备份文件保留，界面据此提示用备份还原。
        """
        with self._lock:
            if self._initialized:
                return self
            conn = self.connect()
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"数据库 schema 版本 {current} 高于程序支持版本 {SCHEMA_VERSION}，请升级软件或换用备份库"
                )
            if current < SCHEMA_VERSION:
                if current == 0:
                    self._create_schema(conn)
                else:
                    self._upgrade_schema(conn, current)
            self._initialized = True
            return self

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        """全新数据库：单个事务执行完整建库脚本。"""
        script = schema_path().read_text(encoding="utf-8")
        wrapped = f"BEGIN;\n{script}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;"
        try:
            conn.executescript(wrapped)
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # 事务可能已被自动结束
                pass
            raise DatabaseError(f"初始化数据库失败：{exc}") from exc
        logger.info(
            "数据库初始化完成：%s（schema v%s）", self._db_path or ":memory:", SCHEMA_VERSION
        )

    def _upgrade_schema(self, conn: sqlite3.Connection, current: int) -> None:
        """老数据库：先备份，再逐版本迁移（每步一个事务）。"""
        safety = self._backup_before_upgrade(current, SCHEMA_VERSION)
        try:
            for target in range(current + 1, SCHEMA_VERSION + 1):
                migrations.apply_step(conn, target)
        except DatabaseError as exc:
            hint = f"（升级前备份：{safety}）" if safety else "（内存数据库无备份）"
            raise DatabaseError(f"{exc}{hint}") from exc
        logger.info(
            "数据库已升级：v%s -> v%s（备份：%s）",
            current,
            SCHEMA_VERSION,
            safety or "无",
        )

    def _backup_before_upgrade(self, current: int, target: int) -> Path | None:
        """升级前在线备份；内存库或文件尚不存在时跳过。"""
        if self._db_path is None or not self._db_path.exists():
            return None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safety = self._db_path.with_name(f"{self._db_path.name}.before-v{target}-{stamp}")
        return self.backup(safety)

    # ------------------------------------------------------------------
    # 事务
    # ------------------------------------------------------------------
    def _begin(self, conn: sqlite3.Connection, immediate: bool) -> None:
        sql = "BEGIN IMMEDIATE" if immediate else "BEGIN"
        last_exc: Exception | None = None
        for attempt in range(_LOCK_RETRIES):
            try:
                conn.execute(sql)
                return
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise DatabaseError(f"开启事务失败：{exc}") from exc
                last_exc = exc
                time.sleep(_RETRY_DELAYS[attempt])
        raise DatabaseError(f"数据库繁忙（可能被其它进程占用），开启事务失败：{last_exc}") from last_exc

    @contextmanager
    def transaction(self, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """显式事务：正常退出 COMMIT，异常 ROLLBACK；嵌套调用自动降级为 SAVEPOINT。"""
        conn = self.connect()
        with self._lock:
            depth = int(getattr(self._local, "tx_depth", 0))
            if depth == 0:
                self._begin(conn, immediate)
                self._local.tx_depth = 1
                try:
                    yield conn
                except BaseException:
                    self._local.tx_depth = 0
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error as exc:
                        logger.warning("事务回滚失败：%s", exc)
                    raise
                else:
                    self._local.tx_depth = 0
                    try:
                        conn.execute("COMMIT")
                    except sqlite3.Error:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
            else:
                name = f"sp_{depth + 1}"
                conn.execute(f"SAVEPOINT {name}")
                self._local.tx_depth = depth + 1
                try:
                    yield conn
                except BaseException:
                    self._local.tx_depth = depth
                    conn.execute(f"ROLLBACK TO {name}")
                    conn.execute(f"RELEASE {name}")
                    raise
                else:
                    self._local.tx_depth = depth
                    conn.execute(f"RELEASE {name}")

    @contextmanager
    def savepoint(self, name: str) -> Iterator[sqlite3.Connection]:
        """独立命名保存点（可在事务内外使用）。"""
        if not name.isidentifier():
            raise ValueError(f"SAVEPOINT 名称非法：{name!r}")
        conn = self.connect()
        conn.execute(f"SAVEPOINT {name}")
        try:
            yield conn
        except BaseException:
            conn.execute(f"ROLLBACK TO {name}")
            conn.execute(f"RELEASE {name}")
            raise
        else:
            conn.execute(f"RELEASE {name}")

    # ------------------------------------------------------------------
    # SQL 执行
    # ------------------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> sqlite3.Cursor:
        try:
            return self.connect().execute(sql, params)
        except sqlite3.OperationalError as exc:
            raise DatabaseError(f"SQL 执行失败：{exc}") from exc

    def executemany(
        self,
        sql: str,
        seq_params: Sequence[Sequence[Any] | Mapping[str, Any]],
    ) -> sqlite3.Cursor:
        try:
            return self.connect().executemany(sql, seq_params)
        except sqlite3.OperationalError as exc:
            raise DatabaseError(f"SQL 批量执行失败：{exc}") from exc

    def query_one(
        self,
        sql: str,
        params: Sequence[Any] | Mapping[str, Any] = (),
    ) -> sqlite3.Row | None:
        return self.execute(sql, params).fetchone()

    def query_all(
        self,
        sql: str,
        params: Sequence[Any] | Mapping[str, Any] = (),
    ) -> list[sqlite3.Row]:
        return list(self.execute(sql, params).fetchall())

    def query_scalar(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> Any:
        row = self.query_one(sql, params)
        return None if row is None else row[0]

    # ------------------------------------------------------------------
    # 维护工具
    # ------------------------------------------------------------------
    def table_names(self) -> list[str]:
        rows = self.query_all(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        return [row["name"] for row in rows]

    def view_names(self) -> list[str]:
        rows = self.query_all("SELECT name FROM sqlite_master WHERE type = 'view' ORDER BY name")
        return [row["name"] for row in rows]

    def backup(self, target: str | Path) -> Path:
        """在线备份数据库（导出/归档用，不中断采集）。"""
        target_path = Path(target).expanduser().resolve()
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DatabaseError(f"备份目录不可写：{target_path.parent} -> {exc}") from exc
        with self._lock:
            source = self.connect()
            dest = sqlite3.connect(str(target_path))
            try:
                source.backup(dest)
            except sqlite3.Error as exc:
                raise DatabaseError(f"数据库备份失败：{exc}") from exc
            finally:
                dest.close()
        return target_path

    def integrity_check(self) -> tuple[str, list[tuple[Any, ...]]]:
        integrity = str(self.query_scalar("PRAGMA integrity_check"))
        fk_rows = [tuple(row) for row in self.query_all("PRAGMA foreign_key_check")]
        return integrity, fk_rows

    # ------------------------------------------------------------------
    # 备份还原 / 整理
    # ------------------------------------------------------------------
    @staticmethod
    def _inspect_copy(path: Path) -> tuple[set[str], int, str]:
        """只读打开一个备份文件，返回 (表名集合, schema 版本, integrity_check)。"""
        try:
            conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise DatabaseError(f"备份文件无法打开：{path} -> {exc}") from exc
        try:
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        except sqlite3.Error as exc:
            raise DatabaseError(f"备份文件已损坏或不是 SQLite 数据库：{path} -> {exc}") from exc
        finally:
            conn.close()
        return tables, version, integrity

    def restore(self, source: str | Path, *, safety_copy: bool = True) -> Path | None:
        """用备份文件替换当前数据库；返回覆盖前的安全副本路径（未保留时为 None）。

        流程：校验备份 -> 关闭全部连接 -> 保留安全副本 -> 覆盖主库 -> 删掉残留 WAL/SHM -> 重新初始化。
        还原后调用方持有的 DAO 仍然可用（它们每次执行都取当前线程连接）。
        """
        if self._db_path is None:
            raise DatabaseError("内存数据库不支持还原操作")
        src = Path(source).expanduser().resolve()
        if not src.is_file():
            raise DatabaseError(f"备份文件不存在：{src}")
        if src == self._db_path:
            raise DatabaseError("不能把数据库还原到它自己")
        tables, version, integrity = self._inspect_copy(src)
        required = {"t_project", "t_sample_point"}
        missing = required - tables
        if missing:
            raise DatabaseError(f"不是本软件的数据库备份（缺少表：{', '.join(sorted(missing))}）")
        if version > SCHEMA_VERSION:
            raise SchemaVersionError(
                f"备份 schema 版本 {version} 高于程序支持版本 {SCHEMA_VERSION}，请升级软件后再还原"
            )
        if integrity.lower() != "ok":
            raise DatabaseError(f"备份文件完整性校验失败：{integrity}")

        safety: Path | None = None
        with self._lock:
            if safety_copy and self._db_path.exists():
                stamp = time.strftime("%Y%m%d-%H%M%S")
                safety = self._db_path.with_name(f"{self._db_path.name}.before-restore-{stamp}")
                try:
                    shutil.copy2(self._db_path, safety)
                except OSError as exc:
                    raise DatabaseError(f"创建还原前安全副本失败：{exc}") from exc
            self.close_all()
            for suffix in ("-wal", "-shm"):
                stale = self._db_path.with_name(self._db_path.name + suffix)
                try:
                    stale.unlink(missing_ok=True)
                except OSError as exc:
                    raise DatabaseError(f"清理旧 WAL 文件失败：{stale} -> {exc}") from exc
            try:
                shutil.copy2(src, self._db_path)
            except OSError as exc:
                raise DatabaseError(f"覆盖数据库失败：{exc}") from exc
            self.init()
            integrity_now, fk_rows = self.integrity_check()
            if integrity_now.lower() != "ok" or fk_rows:
                raise DatabaseError(
                    f"还原后的数据库校验未通过：integrity={integrity_now}，外键异常 {len(fk_rows)} 行"
                )
            logger.info("数据库已从备份还原：%s -> %s", src, self._db_path)
        return safety

    def vacuum(self) -> None:
        """整理数据库文件（清理后回收磁盘空间，不改变业务数据）。"""
        with self._lock:
            try:
                self.connect().execute("VACUUM")
            except sqlite3.Error as exc:
                raise DatabaseError(f"数据库整理失败：{exc}") from exc

    def close(self) -> None:
        tid = threading.get_ident()
        with self._lock:
            conn = self._conns.pop(tid, None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error as exc:
                logger.warning("关闭数据库连接失败：%s", exc)

    def close_all(self) -> None:
        with self._lock:
            conns = list(self._conns.values())
            self._conns.clear()
            self._local = threading.local()
            self._initialized = False
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error as exc:
                logger.warning("关闭数据库连接失败：%s", exc)

    def __enter__(self) -> "DatabaseManager":
        return self.init()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close_all()


