"""日志初始化：控制台 + 滚动文件（UTF-8），CLI 与 GUI 共用。

约定：
* 默认写到软件目录的 ``logs/<filename>``，2 MB × 3 份自动轮转，
  现场连续跑一周也不会把磁盘写满；
* 文件处理器固定 ``encoding="utf-8"``：Windows 控制台是 GBK，
  但日志文件必须能被编辑器 / 工单系统正常打开；
* ``FG_LOG_DIR`` 可把日志改到其它目录（打包后放到可写位置、现场 U 盘等）；
* ``FG_NO_FILE_LOG=1`` 只输出到控制台（单元测试默认打开，避免污染
  ``logs/collector.log``，见 ``tests/__init__.py``）；
* 日志目录不可写时退回"只打控制台"，绝不因为日志起不来而中断采集。
"""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3

_TRUTHY = {"1", "true", "yes", "on"}


def resolve_log_dir(default: Path) -> Path:
    """``FG_LOG_DIR`` 优先，否则用调用方给的默认目录。"""
    override = os.environ.get("FG_LOG_DIR")
    if override and override.strip():
        return Path(override).expanduser()
    return Path(default)


def file_logging_disabled() -> bool:
    """``FG_NO_FILE_LOG=1/true/yes/on`` 时只写控制台。"""
    return os.environ.get("FG_NO_FILE_LOG", "").strip().lower() in _TRUTHY


def setup_logging(
    *,
    verbose: bool = False,
    log_dir: Path,
    filename: str = "collector.log",
    console: bool = True,
    max_bytes: int = MAX_BYTES,
    backup_count: int = BACKUP_COUNT,
) -> Path | None:
    """配置根日志，返回实际写入的日志文件路径（未启用文件日志时为 None）。

    可重复调用：``force=True`` 会替换掉上一次的处理器，避免脚本 / 测试
    反复调用 ``main()`` 后 handler 越堆越多。
    """
    handlers: list[logging.Handler] = []
    if console:
        handlers.append(logging.StreamHandler(stream=sys.stderr))

    log_file: Path | None = None
    if not file_logging_disabled():
        directory = resolve_log_dir(log_dir)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            log_file = directory / filename
            handlers.append(
                RotatingFileHandler(
                    log_file,
                    maxBytes=max(0, int(max_bytes)),
                    backupCount=max(0, int(backup_count)),
                    encoding="utf-8",
                )
            )
        except OSError:
            # 只读介质 / 权限不足：保住控制台输出即可
            log_file = None

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=LOG_FORMAT,
        handlers=handlers,
        force=True,
    )
    return log_file
