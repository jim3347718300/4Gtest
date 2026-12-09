"""免 root ADB 采集器：从手机拉取 4G 射频数据，解析 / 聚合后写入 survey_data.db。

分层（自下而上）：
    adb_locator / adb_client   与 adb.exe 进程交互，统一超时与错误语义
    device / vendor_profiles   设备发现、无线连接、厂商差异表
    parsers/*                  纯文本解析（dumpsys / getprop），不碰进程与数据库
    stats / events             采样序列的聚合统计、异常事件状态机
    collect_service            串起"采样 -> 聚合 -> 事务提交"，只调用 services 层
    cli                        命令行入口（python -m collector.cli ...）

所有模块都不依赖第三方库，只用标准库 + 本项目 db/ 与 services/ 层。
"""

from collector.config import CollectorConfig
from collector.errors import (
    AdbCommandError,
    AdbNotFoundError,
    CollectorError,
    DeviceNotFoundError,
    DeviceOfflineError,
    DeviceUnauthorizedError,
    ParseError,
)
from collector.network_probe import AdbNetworkProbe, PingResult, SpeedResult
from collector.voice_call import AdbVoiceDialer, VoiceCallOutcome

__all__ = [
    "AdbCommandError",
    "AdbNetworkProbe",
    "AdbNotFoundError",
    "AdbVoiceDialer",
    "CollectorConfig",
    "CollectorError",
    "DeviceNotFoundError",
    "DeviceOfflineError",
    "DeviceUnauthorizedError",
    "ParseError",
    "PingResult",
    "SpeedResult",
    "VoiceCallOutcome",
]
