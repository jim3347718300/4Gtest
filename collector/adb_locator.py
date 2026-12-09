"""定位 adb 可执行文件。

优先级：显式配置 > 软件目录 tools/platform-tools > 系统 PATH。
不去自动下载（现场网络受限时行为要可预期），只给出明确的中文提示。
"""

from __future__ import annotations

import shutil
from pathlib import Path

from collector.config import CollectorConfig, TOOLS_DIR
from collector.errors import AdbNotFoundError

DOWNLOAD_HINT = (
    "请把 Android platform-tools 解压到 "
    f"{TOOLS_DIR}（保证 {TOOLS_DIR / 'adb.exe'} 存在），"
    "或设置环境变量 ADB_PATH 指向 adb.exe。"
)


def resolve_adb_path(config: CollectorConfig | None = None, *, explicit: str | Path | None = None) -> Path:
    """返回可用的 adb 路径；找不到时抛 AdbNotFoundError。"""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit))
    if config is not None:
        candidates.extend(config.adb_candidates)
    else:
        candidates.append(TOOLS_DIR / "adb.exe")
        candidates.append(TOOLS_DIR / "adb")

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    found = shutil.which("adb")
    if found:
        return Path(found)

    raise AdbNotFoundError(f"未找到 adb 可执行文件。{DOWNLOAD_HINT}")


def adb_is_available(config: CollectorConfig | None = None) -> bool:
    try:
        resolve_adb_path(config)
    except AdbNotFoundError:
        return False
    return True
