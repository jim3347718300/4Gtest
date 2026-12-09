"""网络性能探测：Ping / 下载 / 上传（优先在手机侧执行，必要时主机兜底）。

为什么优先用手机侧 `curl`：
    自动化测试要测的是「手机当前驻留小区的真实速率」，在电脑上跑测速
    测到的是电脑宽带，口径完全不同。因此速率测试默认通过 adb shell 调用
    手机自带 curl；只有手机没有 curl / 端点不可达时才回退到主机，并在
    SpeedResult.source 里明确标记，界面会显示「主机兜底」提示。
"""

from __future__ import annotations

import logging
import re
import shlex
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

from collector.adb_client import AdbClient
from collector.errors import CollectorError

logger = logging.getLogger(__name__)

DEFAULT_PING_HOST = "223.5.5.5"
DEFAULT_DOWN_URL = "https://speed.cloudflare.com/__down?bytes=10000000"
DEFAULT_UP_URL = "https://speed.cloudflare.com/__up"
MAX_HOST_FALLBACK_BYTES = 24 * 1024 * 1024

# 「Ping 目标」下拉里预置的国内常用免费目标（IP, 说明）：
# 公共 DNS 基本是 anycast，各省都近；三大运营商 DNS 落在各自承载网内，
# 更接近「手机 → 本网网关」的时延口径。任意公网 IP / 域名仍可手动输入。
PING_HOST_PRESETS: tuple[tuple[str, str], ...] = (
    ("223.5.5.5", "阿里 DNS"),
    ("223.6.6.6", "阿里 DNS 备"),
    ("119.29.29.29", "腾讯 DNS"),
    ("182.254.116.116", "腾讯 DNS 备"),
    ("180.76.76.76", "百度 DNS"),
    ("114.114.115.115", "114 DNS"),
    ("210.2.4.8", "CNNIC DNS"),
    ("211.136.17.107", "移动 DNS·北京"),
    ("211.136.112.50", "移动 DNS·上海"),
    ("202.96.128.86", "电信 DNS·广东"),
    ("61.139.2.69", "电信 DNS·四川"),
    ("218.2.135.1", "电信 DNS·江苏"),
    ("218.30.19.40", "联通 DNS·北京"),
    ("202.99.192.66", "联通 DNS·山西"),
)

_PING_LOSS_RE = re.compile(r"(\d+(?:\.\d+)?)%\s*packet loss")
_PING_COUNT_RE = re.compile(r"(\d+)\s+packets transmitted,\s*(\d+)\s+(?:packets\s+)?received")
_PING_RTT_RE = re.compile(
    r"(?:rtt|round-trip)[^=]*=\s*([\d.]+)/([\d.]+)/([\d.]+)(?:/([\d.]+))?\s*ms",
    re.IGNORECASE,
)
_PING_TIME_RE = re.compile(r"time[=<]\s*([\d.]+)\s*ms", re.IGNORECASE)
_SPEED_RE = re.compile(r"([\d.]+)\s+(\d+)")
_HOST_RE = re.compile(r"^[A-Za-z0-9_.:\-]+$")


@dataclass(frozen=True)
class PingResult:
    """一次 Ping 的结果；失败时 error 非空，绝不把失败伪装成 0ms。"""

    host: str
    sent: int = 0
    received: int = 0
    loss_percent: float | None = None
    avg_ms: float | None = None
    min_ms: float | None = None
    max_ms: float | None = None
    raw: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.received > 0 and self.avg_ms is not None and not self.error


@dataclass(frozen=True)
class SpeedResult:
    """一次上/下行速率测试（Mbps）。source=adb-curl / host-fallback。"""

    direction: str
    mbps: float | None = None
    bytes_transferred: int = 0
    seconds: float = 0.0
    source: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.mbps is not None and self.mbps > 0 and not self.error


# ---------------------------------------------------------------------------
# 解析函数（独立导出，便于离线复核 / 单元测试）
# ---------------------------------------------------------------------------
def parse_ping_output(text: str, host: str = "") -> PingResult:
    """解析 Android toybox / Linux iputils 的 ping 输出。"""
    clean = (text or "").replace("\r", "")
    sent = received = 0
    match = _PING_COUNT_RE.search(clean)
    if match is not None:
        sent, received = int(match.group(1)), int(match.group(2))
    loss: float | None = None
    loss_match = _PING_LOSS_RE.search(clean)
    if loss_match is not None:
        loss = float(loss_match.group(1))
    elif sent:
        loss = round((sent - received) * 100.0 / sent, 2)

    avg = low = high = None
    rtt_match = _PING_RTT_RE.search(clean)
    if rtt_match is not None:
        low = float(rtt_match.group(1))
        avg = float(rtt_match.group(2))
        high = float(rtt_match.group(3))
    else:
        samples = [float(value) for value in _PING_TIME_RE.findall(clean)]
        if samples:
            avg = round(sum(samples) / len(samples), 2)
            low = min(samples)
            high = max(samples)
    if received == 0 and not sent:
        return PingResult(host=host, raw=clean, error="未解析到 ping 统计（命令可能不可用）")
    return PingResult(
        host=host,
        sent=sent,
        received=received,
        loss_percent=loss,
        avg_ms=avg,
        min_ms=low,
        max_ms=high,
        raw=clean,
    )


def parse_curl_speed(text: str, direction: str, source: str = "adb-curl") -> SpeedResult:
    """解析 `curl -w "%{speed_download} %{size_download}"` 的两列输出。"""
    match = _SPEED_RE.search((text or "").replace("\r", ""))
    if match is None:
        return SpeedResult(direction=direction, source=source, error=f"curl 无速率输出：{text[:120]!r}")
    speed = float(match.group(1))  # bytes/s
    size = int(match.group(2))
    return SpeedResult(
        direction=direction,
        mbps=round(speed * 8.0 / 1_000_000.0, 2),
        bytes_transferred=size,
        seconds=round(size / speed, 3) if speed > 0 else 0.0,
        source=source,
    )


# ---------------------------------------------------------------------------
# 探测器
# ---------------------------------------------------------------------------
class AdbNetworkProbe:
    """通过 adb shell 在手机侧执行 Ping / 速率测试。"""

    def __init__(
        self,
        client: AdbClient,
        *,
        ping_host: str = DEFAULT_PING_HOST,
        ping_count: int = 4,
        download_url: str = DEFAULT_DOWN_URL,
        upload_url: str = DEFAULT_UP_URL,
        timeout_s: float = 20.0,
        allow_host_fallback: bool = True,
        command_runner: Callable[[str], tuple[bool, str]] | None = None,
    ) -> None:
        self.client = client
        self.ping_host = ping_host
        self.ping_count = max(1, int(ping_count))
        self.download_url = download_url
        self.upload_url = upload_url
        self.timeout_s = float(timeout_s)
        self.allow_host_fallback = bool(allow_host_fallback)
        self._command_runner = command_runner

    # ------------------------------------------------------------------
    # Ping
    # ------------------------------------------------------------------
    def ping(
        self,
        host: str | None = None,
        *,
        count: int | None = None,
        timeout_s: float | None = None,
    ) -> PingResult:
        target = str(host or self.ping_host or DEFAULT_PING_HOST).strip()
        if not _HOST_RE.match(target):
            return PingResult(host=target, error=f"Ping 目标非法：{target!r}")
        total = max(1, int(count or self.ping_count))
        wait_s = max(1, int(timeout_s or self.timeout_s))
        command = f"ping -c {total} -W {wait_s} {shlex.quote(target)}"
        result = self._shell(command, timeout_s=wait_s + total * 2 + 5)
        if result is None:
            return PingResult(host=target, error="adb shell 不可用")
        ok, output = result
        if not ok:
            return PingResult(host=target, raw=output, error=output.strip() or "ping 执行失败")
        parsed = parse_ping_output(output, host=target)
        if not parsed.ok and not parsed.error:
            return PingResult(
                host=target,
                sent=parsed.sent,
                received=parsed.received,
                loss_percent=parsed.loss_percent,
                avg_ms=parsed.avg_ms,
                min_ms=parsed.min_ms,
                max_ms=parsed.max_ms,
                raw=parsed.raw,
                error="Ping 无回复（检查数据网络 / 目标地址）",
            )
        return parsed

    # ------------------------------------------------------------------
    # 速率
    # ------------------------------------------------------------------
    def download(
        self,
        url: str | None = None,
        *,
        timeout_s: float | None = None,
    ) -> SpeedResult:
        target = str(url or self.download_url or DEFAULT_DOWN_URL).strip()
        seconds = max(5, int(timeout_s or self.timeout_s))
        command = (
            f"curl -L --max-time {seconds} -s -o /dev/null "
            f'-w "%{{speed_download}} %{{size_download}}" {shlex.quote(target)}'
        )
        result = self._shell(command, timeout_s=seconds + 8)
        adb_error = ""
        if result is not None and result[0]:
            parsed = parse_curl_speed(result[1], "download")
            if parsed.ok:
                return parsed
            adb_error = parsed.error or ""
        else:
            adb_error = (result[1] if result else "adb shell 不可用") or "curl 下载失败"
        if self.allow_host_fallback:
            fallback = self._host_download(target, seconds)
            if fallback.ok:
                return SpeedResult(
                    direction=fallback.direction,
                    mbps=fallback.mbps,
                    bytes_transferred=fallback.bytes_transferred,
                    seconds=fallback.seconds,
                    source="host-fallback",
                )
            return SpeedResult(direction="download", source="host-fallback", error=fallback.error or adb_error)
        return SpeedResult(direction="download", source="adb-curl", error=adb_error)

    def upload(
        self,
        url: str | None = None,
        *,
        timeout_s: float | None = None,
        size_mb: int = 5,
    ) -> SpeedResult:
        target = str(url or self.upload_url or DEFAULT_UP_URL).strip()
        seconds = max(5, int(timeout_s or self.timeout_s))
        chunks = max(1, int(size_mb))
        base = (
            f"dd if=/dev/zero bs=1048576 count={chunks} 2>/dev/null | "
            f"curl -s --max-time {seconds} -o /dev/null -X POST --data-binary @- "
            f'-w "%{{speed_upload}} %{{size_upload}}" {shlex.quote(target)}'
        )
        result = self._shell(base, timeout_s=seconds + 8)
        adb_error = ""
        if result is not None and result[0]:
            parsed = parse_curl_speed(result[1], "upload")
            if parsed.ok:
                return parsed
            adb_error = parsed.error or ""
        else:
            adb_error = (result[1] if result else "adb shell 不可用") or "curl 上传失败"

        # 部分 toybox curl 不支持 --data-binary，再试 -T -（从 stdin 读取）
        alternative = (
            f"head -c {chunks * 1048576} /dev/zero | "
            f"curl -s --max-time {seconds} -o /dev/null -T - "
            f'-w "%{{speed_upload}} %{{size_upload}}" {shlex.quote(target)}'
        )
        alt = self._shell(alternative, timeout_s=seconds + 8)
        if alt is not None and alt[0]:
            parsed = parse_curl_speed(alt[1], "upload")
            if parsed.ok:
                return parsed
            adb_error = adb_error or parsed.error or ""
        if self.allow_host_fallback:
            fallback = self._host_upload(target, seconds, chunks)
            if fallback.ok:
                return SpeedResult(
                    direction="upload",
                    mbps=fallback.mbps,
                    bytes_transferred=fallback.bytes_transferred,
                    seconds=fallback.seconds,
                    source="host-fallback",
                )
            return SpeedResult(direction="upload", source="host-fallback", error=fallback.error or adb_error)
        return SpeedResult(direction="upload", source="adb-curl", error=adb_error)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _shell(self, command: str, *, timeout_s: float) -> tuple[bool, str]:
        """返回 (是否成功, 输出)；注入 command_runner 时便于单测。"""
        if self._command_runner is not None:
            try:
                return self._command_runner(command)
            except Exception as exc:  # noqa: BLE001 - 单测替身
                return False, str(exc)
        try:
            result = self.client.shell(command, timeout_s=timeout_s, retry=0)
        except CollectorError as exc:
            return False, str(exc)
        return result.ok, (result.out or result.err or "")

    def _host_download(self, url: str, timeout_s: int) -> SpeedResult:
        started = time.perf_counter()
        total = 0
        request = urllib.request.Request(url, headers={"User-Agent": "4Gtest-speedtest/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310 - 用户可配置
                while total < MAX_HOST_FALLBACK_BYTES:
                    if time.perf_counter() - started >= timeout_s:
                        break
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return SpeedResult(direction="download", source="host-fallback", error=f"主机下载失败：{exc}")
        elapsed = max(0.001, time.perf_counter() - started)
        if total <= 0:
            return SpeedResult(direction="download", source="host-fallback", error="主机下载无数据")
        return SpeedResult(
            direction="download",
            mbps=round(total * 8.0 / elapsed / 1_000_000.0, 2),
            bytes_transferred=total,
            seconds=round(elapsed, 3),
            source="host-fallback",
        )

    def _host_upload(self, url: str, timeout_s: int, size_mb: int) -> SpeedResult:
        payload = b"\0" * (min(size_mb, 8) * 1024 * 1024)
        request = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={"Content-Type": "application/octet-stream", "User-Agent": "4Gtest-speedtest/1.0"},
        )
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310
                response.read(1024)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return SpeedResult(direction="upload", source="host-fallback", error=f"主机上传失败：{exc}")
        elapsed = max(0.001, time.perf_counter() - started)
        return SpeedResult(
            direction="upload",
            mbps=round(len(payload) * 8.0 / elapsed / 1_000_000.0, 2),
            bytes_transferred=len(payload),
            seconds=round(elapsed, 3),
            source="host-fallback",
        )



