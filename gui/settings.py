"""界面本地设置：窗口状态、上次工程、执行参数、扫描间隔、导出目录。

设置保存在程序目录下的 ``gui.ini``（绿色版，可随程序一起拷贝），
不写入数据库，也不影响采集数据。需要临时隔离时可用环境变量
``FG_GUI_SETTINGS`` 指向另一个文件（GUI 冒烟测试就是这么做的）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from PyQt5.QtCore import QByteArray, QSettings

from collector.config import ROOT_DIR


def default_settings_path() -> Path:
    """返回 gui.ini 路径；环境变量优先，便于测试 / 多套配置。"""
    override = os.environ.get("FG_GUI_SETTINGS", "").strip()
    return Path(override) if override else ROOT_DIR / "gui.ini"


class GuiSettings:
    """QSettings 的类型安全封装（值统一用 JSON 保存，避免 INI 类型歧义）。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_settings_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._settings = QSettings(str(self.path), QSettings.IniFormat)

    # ------------------------------------------------------------------
    # 基础读写
    # ------------------------------------------------------------------
    def value(self, key: str, default: Any = None) -> Any:
        return self._settings.value(key, default)

    def set_value(self, key: str, value: Any, *, sync: bool = False) -> None:
        self._settings.setValue(key, value)
        if sync:
            self._settings.sync()

    def sync(self) -> None:
        self._settings.sync()

    def _json_value(self, key: str, default: dict[str, Any]) -> dict[str, Any]:
        raw = self._settings.value(key, "")
        if not raw:
            return dict(default)
        try:
            loaded = json.loads(str(raw))
        except (TypeError, ValueError):
            return dict(default)
        return loaded if isinstance(loaded, dict) else dict(default)

    # ------------------------------------------------------------------
    # 上次工程 / 页面
    # ------------------------------------------------------------------
    def last_project_id(self) -> int | None:
        raw = self._settings.value("session/last_project_id", "")
        try:
            return int(raw) if str(raw).strip() else None
        except (TypeError, ValueError):
            return None

    def set_last_project_id(self, project_id: int | None) -> None:
        self.set_value("session/last_project_id", "" if project_id is None else int(project_id))

    def last_page(self) -> int:
        try:
            return int(self._settings.value("session/last_page", 0))
        except (TypeError, ValueError):
            return 0

    def set_last_page(self, index: int) -> None:
        self.set_value("session/last_page", int(index))

    def last_page_key(self) -> str:
        """六模块布局下记录具体页面 key（project / points / ...）。"""
        return str(self._settings.value("session/last_page_key", "") or "").strip()

    def set_last_page_key(self, page_key: str) -> None:
        # English: the page key is the durable format. ``last_page`` (module
        # index) is still written for backward compatibility with older builds.
        self.set_value("session/last_page_key", str(page_key or "").strip())

    # ------------------------------------------------------------------
    # 执行参数
    # ------------------------------------------------------------------
    def execution(self) -> dict[str, Any]:
        return self._json_value("execution/params", {})

    def save_execution(self, values: dict[str, Any]) -> None:
        self.set_value("execution/params", json.dumps(values, ensure_ascii=False))

    # ------------------------------------------------------------------
    # 设备扫描
    # ------------------------------------------------------------------
    def device(self) -> dict[str, Any]:
        return self._json_value("device/scan", {})

    def save_device(self, values: dict[str, Any]) -> None:
        self.set_value("device/scan", json.dumps(values, ensure_ascii=False))

    # ------------------------------------------------------------------
    # 导出目录
    # ------------------------------------------------------------------
    def export_dir(self) -> str:
        return str(self._settings.value("export/dir", "") or "")

    def set_export_dir(self, path: str | Path) -> None:
        self.set_value("export/dir", str(path))

    # ------------------------------------------------------------------
    # 窗口几何 / splitter
    # ------------------------------------------------------------------
    def window_geometry(self) -> QByteArray | None:
        value = self._settings.value("window/geometry")
        return value if isinstance(value, QByteArray) else None

    def window_state(self) -> QByteArray | None:
        value = self._settings.value("window/state")
        return value if isinstance(value, QByteArray) else None

    def save_window(self, geometry: QByteArray, state: QByteArray | None = None) -> None:
        self._settings.setValue("window/geometry", geometry)
        if state is not None:
            self._settings.setValue("window/state", state)

    def save_splitter(self, key: str, sizes: list[int]) -> None:
        self.set_value(f"splitter/{key}", json.dumps([int(item) for item in sizes]))

    def splitter_sizes(self, key: str) -> list[int]:
        raw = self._settings.value(f"splitter/{key}", "")
        if not raw:
            return []
        try:
            values = json.loads(str(raw))
        except (TypeError, ValueError):
            return []
        if not isinstance(values, list):
            return []
        result: list[int] = []
        for item in values:
            try:
                result.append(int(item))
            except (TypeError, ValueError):
                return []
        return result
