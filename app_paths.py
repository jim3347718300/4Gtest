"""运行路径解析：区分只读资源目录和可写数据目录。

源码运行时两者都是项目根目录；PyInstaller 打包后：

* ``resource_dir()`` 指向 ``sys._MEIPASS``（onedir 下即 ``_internal``），
  用于读取 ``db/schema.sql``、``tools/platform-tools``、``apk`` 等随包资源；
* ``data_dir()`` 指向 ``4Gtest.exe`` 所在目录，用于数据库、日志、照片、
  ``gui.ini`` 等运行数据，保证在“当前用户安装”目录下可写。

把这段逻辑集中在这里，避免各模块各自判断 ``sys.frozen`` 造成路径不一致。
"""

from __future__ import annotations

import sys
from pathlib import Path


def is_frozen() -> bool:
    """是否运行在 PyInstaller 打包后的环境中。"""
    return bool(getattr(sys, "frozen", False))


def project_root() -> Path:
    """源码运行时的项目根目录（app_paths.py 所在目录）。"""
    return Path(__file__).resolve().parent


def executable_dir() -> Path:
    """打包后的 exe 所在目录；源码运行时退化为项目根目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return project_root()


def data_dir() -> Path:
    """可写运行数据目录：源码根目录 / exe 所在目录。"""
    return executable_dir()


def resource_dir() -> Path:
    """只读资源目录：源码根目录 / PyInstaller 的 ``_MEIPASS``。"""
    if is_frozen():
        bundle = getattr(sys, "_MEIPASS", None)
        if bundle:
            return Path(bundle).resolve()
        return executable_dir()
    return project_root()


def resource_path(*parts: str) -> Path:
    """拼接资源目录下的路径（不检查是否存在）。"""
    return resource_dir().joinpath(*parts)
