"""采集器异常：全部可从界面层捕获，中文提示可直接展示。"""

from __future__ import annotations

from dataclasses import dataclass


class CollectorError(RuntimeError):
    """采集器所有异常的基类。"""


class AdbNotFoundError(CollectorError):
    """找不到 adb.exe（既没配路径也不在 PATH 里）。"""


class DeviceNotFoundError(CollectorError):
    """adb 没有发现任何设备 / 指定序列号的设备不在线。"""


class DeviceUnauthorizedError(CollectorError):
    """手机端未授权 USB 调试，需要在手机上点"允许"。"""


class DeviceOfflineError(CollectorError):
    """设备处于 offline / unauthorized 之外的不可用状态。"""


class ParseError(CollectorError):
    """解析 dumpsys / getprop 文本失败（格式与预期完全不符）。"""


@dataclass(frozen=True)
class AdbResult:
    """一次 adb 调用的结果快照，成功与否看 ok，不抛异常。"""

    command: str
    ok: bool
    code: int
    out: str = ""
    err: str = ""
    cost_ms: float = 0.0

    @property
    def first_error_line(self) -> str:
        for line in (self.err or self.out).splitlines():
            line = line.strip()
            if line:
                return line
        return ""

    def raise_for_error(self, action: str = "adb 命令") -> "AdbResult":
        if not self.ok:
            raise AdbCommandError(self.command, self.code, self.err or action)
        return self


class AdbCommandError(CollectorError):
    """adb 命令返回非零，或进程超时 / 无法启动。"""

    def __init__(self, command: str, code: int, message: str = "") -> None:
        self.command = command
        self.code = code
        self.message = message
        detail = message or "未知错误"
        super().__init__(f"adb 命令失败（exit={code}）：{command} -> {detail}")
