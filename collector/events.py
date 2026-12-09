"""采样序列 -> 射频异常事件（差分状态机 + 冷却去重）。

事件编码（db/models.EVENT_TYPE 已扩展，历史数据不受影响）：
    weak_coverage     弱覆盖        RSRP <= -105dBm（回升到 -100dBm 重新武装）
    sinr_drop         SINR骤降      3 个样本内 SINR 下降 >= 6dB
    interference      干扰          RSRP >= -95dBm 且 SINR <= 0dB
    out_of_service    脱网          由在服变为脱网（非通话中）
    handover_fail     切换失败      通话中脱网
    handover_success  切换成功      通话中 PCI 变化
    cell_reselection  小区重选      非通话中 PCI 变化
    call_drop         掉话          通话结束且断开原因异常（或脱网）
所有事件都带结构化 detail（kind/label/message/rsrp/sinr/earfcn），界面与报表可直接展示。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

from collector.merge import SampleMetrics
from db.models import TIME_FORMAT, RfEvent

EVENT_TYPE_FOR_KIND: dict[str, str] = {
    "weak_coverage": "weak_coverage",
    "interference": "interference",
    "sinr_drop": "sinr_drop",
    "out_of_service": "out_of_service",
    "cell_reselection": "cell_reselection",
    "handover_success": "handover_success",
    "handover_fail": "handover_fail",
    "call_drop": "call_drop",
}

KIND_LABELS: dict[str, str] = {
    "weak_coverage": "弱覆盖",
    "interference": "干扰",
    "sinr_drop": "SINR骤降",
    "out_of_service": "脱网",
    "cell_reselection": "小区重选",
    "handover_success": "切换成功",
    "handover_fail": "切换失败（通话中脱网）",
    "call_drop": "掉话",
}


@dataclass
class EventConfig:
    """阈值全部可调，现场可按运营商口径微调。"""

    weak_rsrp: float = -105.0
    weak_release_rsrp: float = -100.0
    interference_rsrp: float = -95.0
    interference_sinr: float = 0.0
    sinr_drop_db: float = 6.0
    sinr_drop_window: int = 3
    cooldown_s: float = 5.0


class EventDetector:
    """逐样本喂入，返回本次新产生的事件。"""

    def __init__(self, config: EventConfig | None = None, *, point_id: int | None = None) -> None:
        self.config = config or EventConfig()
        self.point_id = point_id
        self._prev: SampleMetrics | None = None
        self._sinr_history: list[float] = []
        self._weak_active = False
        self._in_call = False
        self._last_emit: dict[str, datetime] = {}

    # ------------------------------------------------------------------
    def feed(self, sample: SampleMetrics) -> list[RfEvent]:
        events: list[RfEvent] = []
        previous = self._prev
        in_service = sample.in_service

        if previous is not None and previous.in_service and not in_service:
            kind = "handover_fail" if self._in_call else "out_of_service"
            events.extend(self._emit(kind, sample, previous, "服务小区丢失"))

        if in_service and sample.rsrp is not None:
            if not self._weak_active and sample.rsrp <= self.config.weak_rsrp:
                self._weak_active = True
                events.extend(self._emit("weak_coverage", sample, previous, f"RSRP={sample.rsrp}dBm"))
            elif self._weak_active and sample.rsrp >= self.config.weak_release_rsrp:
                self._weak_active = False

        if sample.sinr is not None and self._sinr_history:
            recent = max(self._sinr_history[-self.config.sinr_drop_window :])
            if recent - sample.sinr >= self.config.sinr_drop_db:
                events.extend(
                    self._emit("sinr_drop", sample, previous, f"SINR {recent:.1f}->{sample.sinr:.1f}dB")
                )

        if (
            sample.rsrp is not None
            and sample.sinr is not None
            and sample.rsrp >= self.config.interference_rsrp
            and sample.sinr <= self.config.interference_sinr
        ):
            events.extend(
                self._emit(
                    "interference",
                    sample,
                    previous,
                    f"RSRP={sample.rsrp}dBm 但 SINR={sample.sinr}dB",
                )
            )

        if previous is not None and previous.pci is not None and sample.pci is not None:
            if previous.pci != sample.pci:
                kind = "handover_success" if self._in_call else "cell_reselection"
                events.extend(
                    self._emit(kind, sample, previous, f"PCI {previous.pci}->{sample.pci}")
                )

        if previous is not None and self._in_call and sample.call_state == 0:
            cause = sample.disconnect_cause
            if (cause not in (None, -1, 0)) or not in_service:
                events.extend(
                    self._emit(
                        "call_drop",
                        sample,
                        previous,
                        f"disconnect_cause={cause} in_service={in_service}",
                    )
                )

        self._in_call = sample.call_state in (1, 2)
        if sample.sinr is not None:
            self._sinr_history.append(float(sample.sinr))
            if len(self._sinr_history) > 12:
                self._sinr_history.pop(0)
        self._prev = sample
        return events

    def finish(self) -> list[RfEvent]:
        """采样结束时的收尾事件（当前口径无收尾事件，保留接口）。"""
        return []


    # ------------------------------------------------------------------
    def _cooldown_ok(self, kind: str, moment: datetime) -> bool:
        last = self._last_emit.get(kind)
        if last is not None and (moment - last).total_seconds() < self.config.cooldown_s:
            return False
        self._last_emit[kind] = moment
        return True

    def _emit(
        self,
        kind: str,
        sample: SampleMetrics,
        previous: SampleMetrics | None,
        message: str,
        **extra: Any,
    ) -> list[RfEvent]:
        if not self._cooldown_ok(kind, sample.captured_at):
            return []
        detail: dict[str, Any] = {
            "kind": kind,
            "label": KIND_LABELS.get(kind, kind),
            "message": message,
            "rsrp": sample.rsrp,
            "rsrq": sample.rsrq,
            "sinr": sample.sinr,
            "earfcn": sample.earfcn,
            "band": sample.band,
            "plmn": sample.plmn,
            "pci": sample.pci,
            "in_service": sample.in_service,
        }
        detail.update({key: value for key, value in extra.items() if value is not None})
        return [
            RfEvent(
                point_id=self.point_id,
                event_time=sample.captured_at.strftime(TIME_FORMAT),
                event_type=EVENT_TYPE_FOR_KIND.get(kind, "other"),
                event_detail=json.dumps(detail, ensure_ascii=False, separators=(",", ":")),
                before_pci=previous.pci if previous is not None else None,
                after_pci=sample.pci,
                rsrp_before=previous.rsrp if previous is not None else None,
                sinr_before=previous.sinr if previous is not None else None,
            )
        ]


def detect_events(
    samples: Sequence[SampleMetrics],
    *,
    config: EventConfig | None = None,
    point_id: int | None = None,
) -> list[RfEvent]:
    """对一段采样序列一次性跑完状态机（测试 / 离线复算用）。"""
    detector = EventDetector(config, point_id=point_id)
    events: list[RfEvent] = []
    for sample in samples:
        events.extend(detector.feed(sample))
    events.extend(detector.finish())
    return events


def event_summary(event: RfEvent) -> str:
    """事件一句话摘要（CLI 与日志共用）。"""
    try:
        detail = json.loads(event.event_detail or "{}")
    except json.JSONDecodeError:
        detail = {}
    label = detail.get("label") or event.event_type or "事件"
    message = detail.get("message") or ""
    return f"{event.event_time} [{label}] {message}".strip()
