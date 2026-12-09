"""PyQt5 界面层：页面只调用 services 层，所有数据读写经 DAO。"""

from gui.app import run
from gui.context import AppContext, build_context
from gui.main_window import MainWindow

__all__ = ["AppContext", "MainWindow", "build_context", "run"]
