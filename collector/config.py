"""采集器配置：adb 路径、超时、采样节奏、日志目录。

默认值面向“软件目录即工作目录”的绿色部署：
    tools\\platform-tools\\adb.exe   adb 二进制（随软件分发）
    survey_data.db                 数据库（与 db 层一致）
    logs\\collector                采集日志 / 原始报文归档

源码运行时 ``ROOT_DIR`` 为项目根目录；PyInstaller 打包后为 exe 所在目录。
adb、APK 等只读资源单独从 ``RESOURCE_DIR``（onedir 下为 ``_internal``）读取。

命令行与环境变量（ADB_PATH / ANDROID_SERIAL / FG_INTERVAL_MS / FG_SAMPLE_COUNT / FG_DB_PATH）
都可以覆盖，便于现场临时调整。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from app_paths import data_dir, resource_dir

ROOT_DIR = data_dir()
RESOURCE_DIR = resource_dir()
TOOLS_DIR = RESOURCE_DIR / "tools" / "platform-tools"
LOG_DIR = ROOT_DIR / "logs"
PROBE_DIR = LOG_DIR / "probe_bootstrap"
LOCAL_APK_DIR = RESOURCE_DIR / "apk"
DEFAULT_DB_PATH = ROOT_DIR / "survey_data.db"
# 点位四周照片（可选步骤）落盘目录：photos/<工程>/<楼层>/p<点位>/
PHOTO_DIR = ROOT_DIR / "photos"


_ADB_NAMES = ("adb.exe", "adb")


def candidate_adb_paths() -> tuple[Path, ...]:
    """按优先级返回 adb 可能所在的位置（不判断是否存在）。"""
    return tuple(TOOLS_DIR / name for name in _ADB_NAMES)


def _as_int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _as_bool(value: object, default: bool) -> bool:
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _as_float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class CollectorConfig:
    """一次采集任务的完整参数（不可变，需要改动时用 with_overrides）。"""

    adb_path: Path | None = None
    serial: str | None = None
    tcpip_port: int = 5555
    interval_ms: int = 1000
    sample_count: int = 10
    shell_timeout_s: float = 15.0
    connect_timeout_s: float = 10.0
    retry: int = 1
    use_apk: bool = True
    db_path: Path = DEFAULT_DB_PATH
    probe_dir: Path = PROBE_DIR
    log_dir: Path = LOG_DIR
    # 四周照片：本地目录 + 等待手机端拍完 4 张的超时（真人转动手机需要时间）
    photo_dir: Path = PHOTO_DIR
    photo_timeout_s: float = 240.0
    # 自动化测试参数（Ping / 速率 / 语音拨测 / 点位间隔）
    ping_host: str = "223.5.5.5"
    ping_count: int = 4
    speed_down_url: str = "https://speed.cloudflare.com/__down?bytes=10000000"
    speed_up_url: str = "https://speed.cloudflare.com/__up"
    speed_timeout_s: float = 20.0
    speed_host_fallback: bool = True
    voice_number: str = "10086"
    voice_hold_s: float = 30.0
    voice_loops: int = 5
    voice_connect_timeout_s: float = 30.0
    point_interval_s: float = 3.0

    # ------------------------------------------------------------------
    # 构造 / 校验
    # ------------------------------------------------------------------
    def __post_init__(self) -> None:
        if self.adb_path is not None and not isinstance(self.adb_path, Path):
            object.__setattr__(self, "adb_path", Path(str(self.adb_path)))
        for name in ("db_path", "probe_dir", "log_dir", "photo_dir"):
            value = getattr(self, name)
            if not isinstance(value, Path):
                object.__setattr__(self, name, Path(str(value)))
        if not 1 <= int(self.tcpip_port) <= 65535:
            raise ValueError(f"端口非法：{self.tcpip_port}")
        if int(self.interval_ms) < 50:
            raise ValueError(f"采样间隔必须 >= 50ms：{self.interval_ms}")
        if int(self.sample_count) < 1:
            raise ValueError(f"采样次数必须 >= 1：{self.sample_count}")
        if float(self.shell_timeout_s) <= 0 or float(self.connect_timeout_s) <= 0:
            raise ValueError("超时必须为正数")
        if int(self.retry) < 0:
            raise ValueError(f"重试次数不能为负数：{self.retry}")
        if int(self.ping_count) < 1:
            raise ValueError(f"Ping 次数必须 >= 1：{self.ping_count}")
        if int(self.voice_loops) < 1:
            raise ValueError(f"拨测次数必须 >= 1：{self.voice_loops}")
        if float(self.voice_hold_s) <= 0:
            raise ValueError(f"拨测保持时长必须为正数：{self.voice_hold_s}")
        if float(self.point_interval_s) < 0:
            raise ValueError(f"点位间隔不能为负数：{self.point_interval_s}")
        if float(self.photo_timeout_s) <= 0:
            raise ValueError(f"四周照片超时必须为正数：{self.photo_timeout_s}")

    # ------------------------------------------------------------------
    # 环境变量
    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, **overrides: object) -> "CollectorConfig":
        """默认值 <- 环境变量 <- 显式参数（后者覆盖前者）。"""
        env: dict[str, object] = {}
        adb_env = os.environ.get("ADB_PATH")
        if adb_env:
            env["adb_path"] = Path(adb_env)
        serial_env = os.environ.get("ANDROID_SERIAL")
        if serial_env:
            env["serial"] = serial_env
        if os.environ.get("FG_INTERVAL_MS"):
            env["interval_ms"] = _as_int(os.environ["FG_INTERVAL_MS"], 1000)
        if os.environ.get("FG_SAMPLE_COUNT"):
            env["sample_count"] = _as_int(os.environ["FG_SAMPLE_COUNT"], 10)
        if os.environ.get("FG_DB_PATH"):
            env["db_path"] = Path(os.environ["FG_DB_PATH"])
        if os.environ.get("FG_USE_APK"):
            env["use_apk"] = _as_bool(os.environ["FG_USE_APK"], True)
        if os.environ.get("FG_PING_HOST"):
            env["ping_host"] = os.environ["FG_PING_HOST"]
        if os.environ.get("FG_SPEED_DOWN_URL"):
            env["speed_down_url"] = os.environ["FG_SPEED_DOWN_URL"]
        if os.environ.get("FG_SPEED_UP_URL"):
            env["speed_up_url"] = os.environ["FG_SPEED_UP_URL"]
        if os.environ.get("FG_SPEED_HOST_FALLBACK"):
            env["speed_host_fallback"] = _as_bool(os.environ["FG_SPEED_HOST_FALLBACK"], True)
        if os.environ.get("FG_VOICE_NUMBER"):
            env["voice_number"] = os.environ["FG_VOICE_NUMBER"]
        if os.environ.get("FG_VOICE_HOLD_S"):
            env["voice_hold_s"] = _as_float(os.environ["FG_VOICE_HOLD_S"], 30.0)
        if os.environ.get("FG_VOICE_LOOPS"):
            env["voice_loops"] = _as_int(os.environ["FG_VOICE_LOOPS"], 5)
        if os.environ.get("FG_POINT_INTERVAL_S"):
            env["point_interval_s"] = _as_float(os.environ["FG_POINT_INTERVAL_S"], 3.0)
        if os.environ.get("FG_PHOTO_DIR"):
            env["photo_dir"] = Path(os.environ["FG_PHOTO_DIR"])
        if os.environ.get("FG_PHOTO_TIMEOUT_S"):
            env["photo_timeout_s"] = _as_float(os.environ["FG_PHOTO_TIMEOUT_S"], 240.0)
        env.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**env)  # type: ignore[arg-type]

    def with_overrides(self, **overrides: object) -> "CollectorConfig":
        """返回替换了部分字段的新配置（None 表示保持原值）。"""
        clean = {k: v for k, v in overrides.items() if v is not None}
        return replace(self, **clean) if clean else self

    # ------------------------------------------------------------------
    # 便捷属性
    # ------------------------------------------------------------------
    @property
    def interval_s(self) -> float:
        return self.interval_ms / 1000.0

    @property
    def adb_candidates(self) -> tuple[Path, ...]:
        if self.adb_path is not None:
            return (self.adb_path,)
        return candidate_adb_paths()

    @property
    def local_apk_dir(self) -> Path:
        """辅助 APK 的本地存放目录（apk --install 不带路径时在这里找）。"""
        return LOCAL_APK_DIR

    def ensure_dirs(self) -> None:
        """创建日志 / 原始报文 / 四周照片目录（幂等）。"""
        for path in (self.log_dir, self.probe_dir, self.photo_dir):
            path.mkdir(parents=True, exist_ok=True)
