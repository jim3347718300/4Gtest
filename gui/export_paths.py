"""导出路径相关的小工具：选文件、选目录、打开目录。

页面上重复的 ``QFileDialog`` 逻辑收在这里，导出中心与执行日志共用；
导出本身仍由 ``gui.exporters`` 完成，不从这里访问数据库。

English boundary: this module only resolves paths and remembers the last
directory in ``GuiSettings``. It never creates CSV/PDF content, so exporters
remain usable from CLI code without importing Qt widgets.
"""

from __future__ import annotations

from pathlib import Path

from PyQt5.QtCore import QUrl
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import QFileDialog, QWidget

from gui.exporters import timestamp_name
from gui.widgets import show_error
from gui.settings import GuiSettings


def default_export_dir(settings: GuiSettings | None) -> Path:
    """返回上次导出目录；没有记录时回退到用户主目录。"""
    text = settings.export_dir() if settings is not None else ""
    return Path(text) if text else Path.home()


def choose_export_path(
    parent: QWidget | None,
    settings: GuiSettings | None,
    prefix: str,
    suffix: str,
    *,
    caption: str = "选择保存位置",
) -> Path | None:
    """选择单个导出文件；取消返回 ``None``，并记住本次目录。"""
    start_dir = default_export_dir(settings)
    default = str(start_dir / timestamp_name(prefix, suffix))
    path_text, _filter = QFileDialog.getSaveFileName(
        parent,
        caption,
        default,
        f"{suffix.upper()} 文件 (*.{suffix});;所有文件 (*.*)",
    )
    if not path_text:
        return None
    path = Path(path_text)
    # English: QFileDialog on Windows does not always append the selected
    # filter suffix; normalize it once here so callers can trust path.suffix.
    if suffix and path.suffix.lower() != f".{suffix.lower()}":
        path = path.with_suffix(f".{suffix.lower()}")
    if settings is not None:
        settings.set_export_dir(path.parent)
        settings.sync()
    return path


def choose_export_directory(
    parent: QWidget | None,
    settings: GuiSettings | None,
    *,
    caption: str = "选择导出目录",
) -> Path | None:
    """选择导出根目录；取消返回 ``None``。"""
    start_dir = default_export_dir(settings)
    folder = QFileDialog.getExistingDirectory(parent, caption, str(start_dir))
    if not folder:
        return None
    path = Path(folder)
    if settings is not None:
        settings.set_export_dir(path)
        settings.sync()
    return path


def open_export_dir(parent: QWidget | None, settings: GuiSettings | None) -> None:
    """打开上次导出目录；没有导出记录时给出明确提示。"""
    folder = settings.export_dir() if settings is not None else ""
    if not folder:
        show_error(parent, "打开导出目录", "还没有导出过文件，请先导出一次")
        return
    path = Path(folder)
    if not path.is_dir():
        show_error(parent, "打开导出目录", f"导出目录不存在：{path}")
        return
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
