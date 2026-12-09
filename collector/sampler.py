"""按节奏拉取注册表快照。

"诚实速率"策略：每次采样顺便记录往返耗时（含 adb 进程启动），
有效间隔 = max(设定间隔, ceil(平均耗时 * 1.2))——宁可如实告诉你"实际 1.3s 一采"，
也不要在界面显示 500ms 却悄悄丢样本。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from math import ceil
from typing import Callable, Sequence

from collector.adb_client import AdbClient
from collector.apk_probe import ApkProbe
from collector.errors import CollectorError
from collector.parsers.cellinfo_json import CellDump
from collector.parsers.registry import RegistrySnapshot, parse_registry

REGISTRY_COMMAND = "dumpsys telephony.registry"

logger = logging.getLogger(__name__)


@dataclass
class SampleRecord:
    """一次采样的结果（失败也保留，便于统计成功率）。"""

    index: int
    captured_at: datetime
    cost_ms: float = 0.0
    text_chars: int = 0
    snapshot: RegistrySnapshot | None = None
    error: str | None = None
    cell_dump: CellDump | None = None
    apk_error: str | None = None

    @property
    def ok(self) -> bool:
        return self.snapshot is not None and self.error is None

    @property
    def identity_source(self) -> str:
        return "apk" if self.cell_dump is not None and self.cell_dump.has_identity else "registry"


class RegistrySampler:
    """单次采样 = 一次 `adb shell dumpsys telephony.registry`（可选再读一次辅助 APK）。"""

    def __init__(
        self,
        client: AdbClient,
        *,
        interval_ms: int = 1000,
        timeout_s: float | None = None,
        max_consecutive_errors: int = 3,
        apk_probe: ApkProbe | None = None,
        apk_max_failures: int = 3,
    ) -> None:
        self.client = client
        self.interval_ms = int(interval_ms)
        self.timeout_s = timeout_s if timeout_s is not None else max(8.0, client.shell_timeout_s)
        self.max_consecutive_errors = max(1, int(max_consecutive_errors))
        self.apk_probe = apk_probe
        self.apk_max_failures = max(1, int(apk_max_failures))
        self.apk_disabled_reason: str | None = None
        self._apk_failures = 0
        self._costs: list[float] = []

    @property
    def apk_enabled(self) -> bool:
        return self.apk_probe is not None and self.apk_disabled_reason is None

    # ------------------------------------------------------------------
    # 速率
    # ------------------------------------------------------------------
    @property
    def rtt_ms_avg(self) -> float:
        if not self._costs:
            return 0.0
        recent = self._costs[-5:]
        return round(sum(recent) / len(recent), 1)

    @property
    def effective_interval_ms(self) -> int:
        """实际能做到的采样间隔（包含 adb 往返）。"""
        if not self._costs:
            return self.interval_ms
        return max(self.interval_ms, int(ceil(self.rtt_ms_avg * 1.2)))

    @property
    def rate_limited(self) -> bool:
        return self.effective_interval_ms > self.interval_ms

    # ------------------------------------------------------------------
    # 采样
    # ------------------------------------------------------------------
    def read_once(self, index: int = 0) -> SampleRecord:
        started = time.perf_counter()
        result = self.client.shell(REGISTRY_COMMAND, timeout_s=self.timeout_s, retry=0)
        captured_at = datetime.now()
        if not result.ok:
            message = result.first_error_line or f"exit={result.code}"
            cost_ms = round((time.perf_counter() - started) * 1000.0, 1)
            return SampleRecord(index, captured_at, cost_ms, len(result.out), None, message)
        try:
            snapshot = parse_registry(result.out, captured_at)
        except Exception as exc:  # 解析层不应把采样线程打死
            cost_ms = round((time.perf_counter() - started) * 1000.0, 1)
            return SampleRecord(index, captured_at, cost_ms, len(result.out), None, f"解析失败：{exc}")
        if not snapshot.phones:
            cost_ms = round((time.perf_counter() - started) * 1000.0, 1)
            return SampleRecord(index, captured_at, cost_ms, len(result.out), None, "注册表无 Phone Id 段")

        dump, apk_error = self._read_apk(captured_at)
        cost_ms = round((time.perf_counter() - started) * 1000.0, 1)
        return SampleRecord(
            index,
            captured_at,
            cost_ms,
            len(result.out),
            snapshot,
            None,
            dump,
            apk_error,
        )

    def _read_apk(self, captured_at: datetime) -> tuple[CellDump | None, str | None]:
        """读一次辅助 APK；连续失败 apk_max_failures 次后自动停用（不影响采样）。"""
        if not self.apk_enabled:
            return None, None
        assert self.apk_probe is not None
        dump, error = self.apk_probe.read_dump(captured_at)
        if error is None:
            self._apk_failures = 0
            return dump, None
        self._apk_failures += 1
        if self._apk_failures >= self.apk_max_failures:
            self.apk_disabled_reason = error
            logger.warning("辅助 APK 连续失败 %d 次，本次采集降级为纯 registry：%s", self._apk_failures, error)
        return dump, error

    def collect(
        self,
        count: int,
        *,
        on_sample: Callable[[SampleRecord], None] | None = None,
        stop_event: threading.Event | None = None,
        sleep: bool = True,
    ) -> list[SampleRecord]:
        """连续采样 count 次；连续失败超过阈值直接抛 CollectorError。"""
        records: list[SampleRecord] = []
        consecutive_errors = 0
        for index in range(max(0, int(count))):
            if stop_event is not None and stop_event.is_set():
                break
            started = time.perf_counter()
            record = self.read_once(index)
            records.append(record)
            if record.ok:
                consecutive_errors = 0
                self._costs.append(record.cost_ms)
            else:
                consecutive_errors += 1
            if on_sample is not None:
                on_sample(record)
            if consecutive_errors >= self.max_consecutive_errors:
                raise CollectorError(
                    f"连续 {consecutive_errors} 次采样失败，最后一次：{record.error}"
                )
            if index + 1 < count and sleep:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                wait_s = max(0.0, (self.effective_interval_ms - elapsed_ms) / 1000.0)
                if stop_event is not None:
                    stop_event.wait(wait_s)
                else:
                    time.sleep(wait_s)
        return records


def successful_snapshots(records: Sequence[SampleRecord]) -> list[RegistrySnapshot]:
    return [record.snapshot for record in records if record.ok and record.snapshot is not None]
