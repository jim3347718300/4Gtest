"""GUI 启动入口：`python -m gui`（或 PyInstaller 打包后的 exe）。

启动顺序：配置 -> 日志 -> 建库/迁移 -> 构建服务 -> 主窗口。
数据库连接在退出时统一关闭，保证 WAL 正确落盘；日志同时写控制台与
`logs/gui.log`（滚动、UTF-8），启动包装脚本重定向的 stderr 只是兜底。
"""

from __future__ import annotations

import ctypes
import logging
import sys

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QGuiApplication
from PyQt5.QtWidgets import QApplication

from collector.config import CollectorConfig
from collector.log_setup import setup_logging
from db.database import DatabaseManager
from gui.context import build_context
from gui.main_window import MainWindow
from gui.theme import apply_theme

logger = logging.getLogger(__name__)


def _enable_windows_dpi_awareness() -> None:
    """在创建 QApplication 前声明 Per-Monitor DPI 感知。

    PyInstaller 的默认 manifest 没有声明 DPI 感知；Windows 会把 150% 缩放
    当成位图拉伸，1360x880 的窗口实际占 2040x1320 像素，底部会被裁掉。
    Qt 的 AA_EnableHighDpiScaling 只有在进程已声明 DPI 感知后才生效。
    """
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        set_context = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if set_context is not None:
            set_context.argtypes = [ctypes.c_void_p]
            set_context.restype = ctypes.c_bool
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            if set_context(ctypes.c_void_p(-4)):
                return
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_int
        # PROCESS_PER_MONITOR_DPI_AWARE = 2；已声明过时返回 E_ACCESSDENIED，
        # 这同样说明不需要再降级处理。
        shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.WinDLL("user32").SetProcessDPIAware()
    except Exception:
        pass


def run(argv: list[str] | None = None) -> int:
    _enable_windows_dpi_awareness()
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    if QApplication.instance() is None:
        try:
            # Qt 5 默认把 1.25/1.5 取整，125%/150% 笔记本上会变成 100%/200%。
            # PassThrough 让窗口、字体和控件按真实缩放比例计算。
            QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
            )
        except (AttributeError, TypeError):
            pass

    config = CollectorConfig.from_env()
    config.ensure_dirs()
    log_file = setup_logging(
        verbose=False,
        log_dir=config.log_dir,
        filename="gui.log",
        # PyInstaller windowed 模式下 stderr 为 None，只写文件日志即可
        console=sys.stderr is not None,
    )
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
