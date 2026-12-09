"""GUI 启动入口：`python -m gui`（或 PyInstaller 打包后的 exe）。

启动顺序：配置 -> 日志 -> 建库/迁移 -> 构建服务 -> 主窗口。
数据库连接在退出时统一关闭，保证 WAL 正确落盘；日志同时写控制台与
`logs/gui.log`（滚动、UTF-8），启动包装脚本重定向的 stderr 只是兜底。
"""

from __future__ import annotations

import logging
import sys

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

from collector.config import CollectorConfig
from collector.log_setup import setup_logging
from db.database import DatabaseManager
from gui.context import build_context
from gui.main_window import MainWindow
from gui.theme import apply_theme

logger = logging.getLogger(__name__)


def run(argv: list[str] | None = None) -> int:
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    config = CollectorConfig.from_env()
    config.ensure_dirs()
    log_file = setup_logging(verbose=False, log_dir=config.log_dir, filename="gui.log")
    logger.info("GUI 启动，数据库：%s（日志：%s）", config.db_path, log_file or "仅控制台")

    app = QApplication(list(sys.argv if argv is None else argv))
    app.setApplicationName("4G 射频信号全量采集工具")
    app.setOrganizationName("4Gtest")
    apply_theme(app)

    db = DatabaseManager(config.db_path).init()
    try:
        context = build_context(db, config)
        window = MainWindow(context)
        window.show()
        return app.exec_()
    finally:
        db.close_all()


if __name__ == "__main__":  # pragma: no cover - 手动启动
    raise SystemExit(run())
