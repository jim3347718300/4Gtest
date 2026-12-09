"""adb 进程封装：统一超时、编码、重试与错误语义。

设计要点：
* 只依赖标准库，`runner` 可注入，单元测试用假进程替换真 adb；
* Windows 下 CREATE_NO_WINDOW，避免每个采样都闪黑框；
* 输出统一按 UTF-8 解码（errors="replace"），中文运营商名不会乱码；
* 超时 / offline 自动 `adb reconnect offline` 后重试一次；
* unauthorized / no devices 映射成领域异常，交给上层给用户中文提示。
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from collector.adb_locator import resolve_adb_path
from collector.config import CollectorConfig
from collector.errors import (
    AdbCommandError,
    AdbNotFoundError,
    AdbResult,
    DeviceNotFoundError,
    DeviceOfflineError,
    DeviceUnauthorizedError,
)

Runner = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]

_RETRY_MARKERS = ("timeout", "offline", "cannot connect", "connection reset", "broken pipe")


def _default_runner(args: list[str], timeout: float) -> "subprocess.CompletedProcess[str]":
    kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":  # pragma: no cover - 仅 Windows 生效
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
    return subprocess.run(args, **kwargs)  # type: ignore[arg-type]


class AdbClient:
    """对 `adb -s <serial> ...` 的最小封装。"""

    def __init__(
        self,
        adb_path: str | Path,
        serial: str | None = None,
        *,
        shell_timeout_s: float = 15.0,
        command_timeout_s: float = 30.0,
        retry: int = 1,
        runner: Runner | None = None,
    ) -> None:
        self.adb_path = Path(adb_path)
        self.serial = serial
        self.shell_timeout_s = float(shell_timeout_s)
        self.command_timeout_s = float(command_timeout_s)
        self.retry = int(retry)
        self._runner: Runner = runner or _default_runner

    # ------------------------------------------------------------------
    # 构造
    # ------------------------------------------------------------------
    @classmethod
    def from_config(cls, config: CollectorConfig, *, runner: Runner | None = None) -> "AdbClient":
        return cls(
            resolve_adb_path(config),
            config.serial,
            shell_timeout_s=config.shell_timeout_s,
            command_timeout_s=config.connect_timeout_s + config.shell_timeout_s,
            retry=config.retry,
            runner=runner,
        )

    def with_serial(self, serial: str | None) -> "AdbClient":
        return AdbClient(
            self.adb_path,
            serial,
            shell_timeout_s=self.shell_timeout_s,
            command_timeout_s=self.command_timeout_s,
            retry=self.retry,
            runner=self._runner,
        )

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    @property
    def target(self) -> list[str]:
        return ["-s", self.serial] if self.serial else []

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_s: float | None = None,
        retry: int | None = None,
        check: bool = False,
    ) -> AdbResult:
        """执行一次 adb 调用；超时 / offline 自动重试。"""
        command = [str(self.adb_path), *self.target, *[str(a) for a in args]]
        timeout = float(timeout_s if timeout_s is not None else self.shell_timeout_s)
        attempts = 1 + int(self.retry if retry is None else retry)
        last = AdbResult(" ".join(command), False, -1, err="未执行")
        for attempt in range(attempts):
            started = time.perf_counter()
            try:
                completed = self._runner(command, timeout)
            except FileNotFoundError as exc:
                raise AdbNotFoundError(f"adb 可执行文件不可用：{self.adb_path} -> {exc}") from exc
            except subprocess.TimeoutExpired:
                cost = (time.perf_counter() - started) * 1000.0
                last = AdbResult(" ".join(command), False, -1, err=f"timeout({timeout:.1f}s)", cost_ms=cost)
            else:
                cost = (time.perf_counter() - started) * 1000.0
                last = AdbResult(
                    " ".join(command),
                    completed.returncode == 0,
                    int(completed.returncode),
                    completed.stdout or "",
                    completed.stderr or "",
                    cost,
                )
                if last.ok:
                    return last
            if attempt + 1 < attempts and self._should_retry(last):
                self.recover()
                continue
            break
        if check:
            last.raise_for_error()
        return last

    def _should_retry(self, result: AdbResult) -> bool:
        text = f"{result.err}\n{result.out}".lower()
        return any(marker in text for marker in _RETRY_MARKERS)

    def recover(self) -> None:
        """尽力恢复连接（失败不抛异常，下一次调用自然报错）。"""
        self.run(["reconnect", "offline"], timeout_s=5.0, retry=0)

    # ------------------------------------------------------------------
    # 常用子命令
    # ------------------------------------------------------------------
    def shell(self, command: str, *, timeout_s: float | None = None, retry: int | None = None) -> AdbResult:
        """在设备上执行 shell 命令（整串透传，支持管道与重定向）。"""
        return self.run(["shell", command], timeout_s=timeout_s, retry=retry)

    def version(self) -> str:
        result = self.run(["version"], timeout_s=self.command_timeout_s, check=True)
        return result.out.strip().splitlines()[0] if result.out.strip() else ""

    def devices(self) -> str:
        return self.run(["devices", "-l"], timeout_s=self.command_timeout_s, check=True).out

    def connect(self, endpoint: str) -> str:
        return self.run(["connect", endpoint], timeout_s=self.command_timeout_s, check=True).out.strip()

    def disconnect(self, endpoint: str | None = None) -> str:
        args = ["disconnect"] + ([endpoint] if endpoint else [])
        return self.run(args, timeout_s=self.command_timeout_s, check=True).out.strip()

    def tcpip(self, port: int) -> str:
        return self.run(["tcpip", str(int(port))], timeout_s=self.command_timeout_s, check=True).out.strip()

    def getprop(self, key: str) -> str:
        return self.shell(f"getprop {key}", retry=0).out.strip()

    # ------------------------------------------------------------------
    # 设备可用性
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_state_lines(text: str) -> list[tuple[str, str]]:
        entries: list[tuple[str, str]] = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and not line.startswith("List of devices"):
                entries.append((parts[0], parts[1]))
        return entries

    def require_device(self) -> str:
        """确认目标设备处于 device 状态，返回其序列号；否则抛中文领域异常。"""
        entries = self._parse_state_lines(self.devices())
        if self.serial:
            for serial, state in entries:
                if serial != self.serial:
                    continue
                if state == "device":
                    return serial
                if state == "unauthorized":
                    raise DeviceUnauthorizedError("手机未授权 USB 调试：请在手机上点「允许」，或重新插拔数据线")
                raise DeviceOfflineError(f"设备状态异常：{self.serial} -> {state}")
            raise DeviceNotFoundError(f"设备不在线：{self.serial}（检查数据线 / adb connect）")
        online = [serial for serial, state in entries if state == "device"]
        chosen: str | None = None
        if len(online) == 1:
            chosen = online[0]
        elif len(online) > 1:
            usb = [serial for serial in online if ":" not in serial]
            if len(usb) == 1:
                chosen = usb[0]
            else:
                raise DeviceNotFoundError("发现多台在线设备，请用 --serial 指定：" + "、".join(online))
        if chosen is None:
            if any(state == "unauthorized" for _, state in entries):
                raise DeviceUnauthorizedError("手机未授权 USB 调试：请在手机上点「允许」")
            raise DeviceNotFoundError("adb 未发现任何设备：请连接手机并开启 USB 调试")
        self.serial = chosen
        return chosen


    def first_serial(self) -> str:
        """返回第一台处于 device 状态的设备序列号。"""
        return self.require_device()

    def has_device(self) -> bool:
        try:
            self.require_device()
        except (DeviceNotFoundError, DeviceUnauthorizedError, DeviceOfflineError):
            return False
        return True

    def raise_command_error(self, action: str) -> "AdbCommandError":
        return AdbCommandError("adb", -1, action)
