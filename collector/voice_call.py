"""语音拨测执行器：自动拨号 -> 等待接通 -> 保持 N 秒 -> 挂断。

数据口径：
    * call_state: 0 空闲 / 1 响铃 / 2 通话中（与 dumpsys telephony.registry 一致）；
    * 保持期间状态回到 0：判定为「掉话」；
    * 接通超时：判定为「未接通」；
    * aborted=True 表示操作员点了停止，不写入一条假的通话结果。
"""

from __future__ import annotations

import logging
import re
import shlex
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from collector.adb_client import AdbClient
from collector.errors import CollectorError
from collector.parsers.registry import parse_registry
from db.models import TIME_FORMAT

logger = logging.getLogger(__name__)

CALL_STATE_IDLE = 0
CALL_STATE_OFFHOOK = 2
_NUMBER_RE = re.compile(r"^[0-9+*#]{3,32}$")

CallTick = Callable[[str, int | None, float], None]


@dataclass(frozen=True)
class VoiceCallOutcome:
    """一次拨测的完整结果（质量等级由界面人工选择，不在这里判定）。"""

    index: int
    number: str
    dialed: bool = False
    connected: bool = False
    duration_s: float = 0.0
    result: str = "no_answer"  # connected / no_answer / dropped
    aborted: bool = False
    error: str = ""
    started_at: str = ""
    ended_at: str = ""
    state_samples: tuple[int, ...] = ()

    @property
    def ok(self) -> bool:
        return self.dialed and not self.aborted and not self.error


class AdbVoiceDialer:
    """封装 `am start ACTION_CALL` / `input keyevent ENDCALL`。"""

    def __init__(self, client: AdbClient, *, poll_interval_s: float = 2.0) -> None:
        self.client = client
        self.poll_interval_s = max(0.2, float(poll_interval_s))
        self.last_error = ""

    # ------------------------------------------------------------------
    # 基础动作
    # ------------------------------------------------------------------
    def call_state(self) -> int | None:
        try:
            result = self.client.shell(
                "dumpsys telephony.registry", timeout_s=self.client.command_timeout_s, retry=0
            )
        except CollectorError as exc:
            self.last_error = str(exc)
            return None
        if not result.ok:
            self.last_error = result.first_error_line or "读取通话状态失败"
            return None
        snapshot = parse_registry(result.out)
        phone = snapshot.serving_phone()
        if phone is None:
            return None
        return phone.call.call_state

    def dial(self, number: str) -> bool:
        target = re.sub(r"\s+", "", str(number or ""))
        if not _NUMBER_RE.match(target):
            self.last_error = f"拨测号码非法：{number!r}（仅支持数字、+、*、#）"
            return False
        command = f"am start -a android.intent.action.CALL -d {shlex.quote('tel:' + target)}"
        try:
            result = self.client.shell(command, timeout_s=self.client.command_timeout_s, retry=0)
        except CollectorError as exc:
            self.last_error = str(exc)
            logger.warning("语音拨测拨号失败：%s", self.last_error)
            return False
        if not result.ok:
            self.last_error = result.first_error_line or "拨号命令执行失败"
            logger.warning("语音拨测拨号失败：%s", self.last_error)
            return False
        return True

    def hangup(self) -> bool:
        """优先 ENDCALL 键，部分 ROM 再补一个 END_CALL 广播。"""
        try:
            result = self.client.shell(
                "input keyevent 6", timeout_s=self.client.command_timeout_s, retry=0
            )
            if not result.ok:
                self.client.shell(
                    "am broadcast -a android.intent.action.END_CALL",
                    timeout_s=self.client.command_timeout_s,
                    retry=0,
                )
            return result.ok
        except CollectorError as exc:
            self.last_error = str(exc)
            return False

    def run_call(
        self,
        index: int,
        number: str,
        *,
        hold_s: float,
        connect_timeout_s: float = 30.0,
        stop_event: threading.Event | None = None,
        on_tick: CallTick | None = None,
    ) -> VoiceCallOutcome:
        started_at = datetime.now().strftime(TIME_FORMAT)
        states: list[int] = []

        def tick(phase: str, state: int | None, elapsed: float) -> None:
            if state is not None:
                states.append(int(state))
            if on_tick is not None:
                on_tick(phase, state, elapsed)

        self.last_error = ""
        if not self.dial(number):
            return VoiceCallOutcome(
                index=index,
                number=str(number),
                started_at=started_at,
                ended_at=datetime.now().strftime(TIME_FORMAT),
                error=self.last_error or "拨号失败",
            )

        # 1) 等待接通
        deadline = time.monotonic() + max(1.0, float(connect_timeout_s))
        started = time.monotonic()
        connected = False
        saw_active = False
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                self.hangup()
                return VoiceCallOutcome(
                    index=index,
                    number=str(number),
                    dialed=True,
                    aborted=True,
                    started_at=started_at,
                    ended_at=datetime.now().strftime(TIME_FORMAT),
                    state_samples=tuple(states),
                    error="操作员停止",
                )
            state = self.call_state()
            tick("connecting", state, max(0.0, deadline - time.monotonic()))
            if state == CALL_STATE_OFFHOOK:
                connected = True
                break
            if state in (1, 2):
                saw_active = True
            # 已经响铃/接通后又回到空闲 = 被叫拒接/提前结束；从未活跃则给 15s 拨号宽限
            if state == CALL_STATE_IDLE and (
                saw_active or time.monotonic() - started >= 15.0
            ):
                break
            if stop_event is not None:
                stop_event.wait(self.poll_interval_s)
            else:
                time.sleep(self.poll_interval_s)

        if not connected:
            self.hangup()
            self._wait_idle(5.0)
            return VoiceCallOutcome(
                index=index,
                number=str(number),
                dialed=True,
                started_at=started_at,
                ended_at=datetime.now().strftime(TIME_FORMAT),
                state_samples=tuple(states),
                result="no_answer",
                error=self.last_error or "等待接通超时",
            )

        # 2) 保持通话（期间掉线 => dropped）
        hold_started = time.monotonic()
        result = "connected"
        while time.monotonic() - hold_started < max(0.1, float(hold_s)):
            if stop_event is not None and stop_event.is_set():
                self.hangup()
                return VoiceCallOutcome(
                    index=index,
                    number=str(number),
                    dialed=True,
                    connected=True,
                    duration_s=round(time.monotonic() - hold_started, 1),
                    aborted=True,
                    started_at=started_at,
                    ended_at=datetime.now().strftime(TIME_FORMAT),
                    state_samples=tuple(states),
                    error="操作员停止",
                )
            state = self.call_state()
            tick("holding", state, round(time.monotonic() - hold_started, 1))
            if state == CALL_STATE_IDLE:
                result = "dropped"
                logger.warning("语音拨测第 %s 次通话提前掉线", index)
                break
            remaining = max(0.0, float(hold_s) - (time.monotonic() - hold_started))
            wait_s = min(self.poll_interval_s, remaining) if remaining else 0.0
            if wait_s > 0:
                if stop_event is not None:
                    stop_event.wait(wait_s)
                else:
                    time.sleep(wait_s)

        duration = round(time.monotonic() - hold_started, 1)
        self.hangup()
        self._wait_idle(5.0)
        return VoiceCallOutcome(
            index=index,
            number=str(number),
            dialed=True,
            connected=True,
            duration_s=duration,
            result=result,
            started_at=started_at,
            ended_at=datetime.now().strftime(TIME_FORMAT),
            state_samples=tuple(states),
        )

    # ------------------------------------------------------------------
    def _wait_idle(self, timeout_s: float) -> None:
        deadline = time.monotonic() + max(0.5, timeout_s)
        broadcast_sent = False
        while time.monotonic() < deadline:
            if self.call_state() == CALL_STATE_IDLE:
                return
            if not broadcast_sent:
                broadcast_sent = True
                try:
                    self.client.shell(
                        "am broadcast -a android.intent.action.END_CALL",
                        timeout_s=self.client.command_timeout_s,
                        retry=0,
                    )
                except CollectorError:
                    pass
            time.sleep(min(0.5, self.poll_interval_s))


class NullVoiceDialer:
    """未配置 adb 时的占位实现：明确返回失败原因，不伪造通话。"""

    def run_call(self, index: int, number: str, **kwargs) -> VoiceCallOutcome:  # noqa: ANN003
        return VoiceCallOutcome(
            index=index,
            number=str(number),
            started_at=datetime.now().strftime(TIME_FORMAT),
            ended_at=datetime.now().strftime(TIME_FORMAT),
            error="语音拨测通道不可用（adb 未连接）",
        )

