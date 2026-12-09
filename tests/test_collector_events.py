"""事件状态机测试：弱覆盖 / 脱网 / SINR 骤降 / 干扰 / 掉话 / 小区变更 / 冷却去重。"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta

from collector.events import (
    EVENT_TYPE_FOR_KIND,
    KIND_LABELS,
    EventConfig,
    EventDetector,
    detect_events,
    event_summary,
)
from collector.merge import SampleMetrics
from db.models import EVENT_TYPE


BASE_TIME = datetime(2026, 12, 7, 10, 0, 0)


def sample(second: int, **overrides) -> SampleMetrics:
    data = {
        "index": second,
        "captured_at": BASE_TIME + timedelta(seconds=second),
        "valid": True,
        "in_service": True,
        "rsrp": -90.0,
        "rsrq": -9.0,
        "sinr": 15.0,
        "earfcn": 38950,
        "band": "B40",
        "pci": None,
        "call_state": 0,
        "disconnect_cause": -1,
    }
    data.update(overrides)
    return SampleMetrics(**data)


def details(event) -> dict:
    return json.loads(event.event_detail or "{}")


class WeakCoverageTest(unittest.TestCase):
    def test_weak_coverage_emits_once(self) -> None:
        events = detect_events([sample(0, rsrp=-110.0), sample(1, rsrp=-112.0)])
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.event_type, "weak_coverage")
        self.assertEqual(details(event)["kind"], "weak_coverage")
        self.assertEqual(event.event_time, "2026-12-07 10:00:00")
        self.assertEqual(event.rsrp_before, None)

    def test_rearm_after_recovery_then_cooldown(self) -> None:
        events = detect_events(
            [
                sample(0, rsrp=-110.0),
                sample(1, rsrp=-95.0),
                sample(6, rsrp=-111.0),
                sample(7, rsrp=-112.0),
            ]
        )
        self.assertEqual([e.event_type for e in events], ["weak_coverage", "weak_coverage"])

    def test_strong_signal_no_event(self) -> None:
        self.assertEqual(detect_events([sample(0), sample(1), sample(2)]), [])


class OutOfServiceTest(unittest.TestCase):
    def test_oos_after_in_service(self) -> None:
        events = detect_events([sample(0), sample(1, in_service=False, rsrp=None)])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "out_of_service")
        self.assertEqual(details(events[0])["kind"], "out_of_service")
        self.assertEqual(details(events[0])["label"], "脱网")
        self.assertEqual(events[0].rsrp_before, -90.0)

    def test_handover_fail_when_in_call(self) -> None:
        events = detect_events(
            [sample(0, call_state=2), sample(1, in_service=False, rsrp=None, call_state=2)]
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "handover_fail")
        self.assertEqual(details(events[0])["kind"], "handover_fail")

    def test_no_event_when_stays_out(self) -> None:
        events = detect_events(
            [sample(0, in_service=False, rsrp=None), sample(1, in_service=False, rsrp=None)]
        )
        self.assertEqual(events, [])


class SinrAndInterferenceTest(unittest.TestCase):
    def test_sinr_drop(self) -> None:
        events = detect_events([sample(0, sinr=22.0), sample(1, sinr=14.0)])
        kinds = [details(e)["kind"] for e in events]
        self.assertIn("sinr_drop", kinds)
        drop = next(e for e in events if details(e)["kind"] == "sinr_drop")
        self.assertEqual(drop.event_type, "sinr_drop")
        self.assertEqual(details(drop)["label"], "SINR骤降")
        self.assertEqual(drop.sinr_before, 22.0)

    def test_interference_good_rsrp_bad_sinr(self) -> None:
        events = detect_events([sample(0, rsrp=-88.0, sinr=-3.0)])
        self.assertEqual([e.event_type for e in events], ["interference"])

    def test_weak_sinr_with_weak_rsrp_is_not_interference(self) -> None:
        events = detect_events([sample(0, rsrp=-112.0, sinr=-3.0)])
        kinds = [details(e)["kind"] for e in events]
        self.assertNotIn("interference", kinds)
        self.assertIn("weak_coverage", kinds)


class CallAndCellChangeTest(unittest.TestCase):
    def test_call_drop_with_disconnect_cause(self) -> None:
        events = detect_events(
            [sample(0, call_state=2), sample(1, call_state=0, disconnect_cause=26)]
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "call_drop")
        self.assertIn("disconnect_cause=26", details(events[0])["message"])

    def test_normal_hangup_is_not_drop(self) -> None:
        events = detect_events([sample(0, call_state=2), sample(1, call_state=0)])
        self.assertEqual(events, [])

    def test_cell_change_records_pci(self) -> None:
        events = detect_events([sample(0, pci=42), sample(1, pci=43)])
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(details(event)["kind"], "cell_reselection")
        self.assertEqual(event.event_type, "cell_reselection")
        self.assertEqual((event.before_pci, event.after_pci), (42, 43))

    def test_cell_change_in_call_is_handover_success(self) -> None:
        events = detect_events(
            [sample(0, pci=42, call_state=2), sample(1, pci=43, call_state=2)]
        )
        self.assertEqual([e.event_type for e in events], ["handover_success"])
        self.assertEqual(details(events[0])["label"], "切换成功")
        self.assertEqual((events[0].before_pci, events[0].after_pci), (42, 43))

    def test_cell_change_without_pci_is_ignored(self) -> None:
        events = detect_events([sample(0), sample(1)])
        self.assertEqual(events, [])

    def test_event_summary(self) -> None:
        detector = EventDetector(EventConfig(), point_id=1)
        events = detector.feed(sample(0, rsrp=-120.0))
        text = event_summary(events[0])
        self.assertIn("弱覆盖", text)
        self.assertIn("RSRP", text)


class EventTypeMappingTest(unittest.TestCase):
    def test_every_kind_maps_to_a_db_code(self) -> None:
        for kind, code in EVENT_TYPE_FOR_KIND.items():
            self.assertIn(code, EVENT_TYPE, f"{kind} 的事件码 {code} 未登记到 db.models.EVENT_TYPE")
            self.assertTrue(EVENT_TYPE[code])

    def test_every_kind_has_label(self) -> None:
        for kind in EVENT_TYPE_FOR_KIND:
            self.assertIn(kind, KIND_LABELS)

    def test_new_rf_event_types_registered(self) -> None:
        for code in ("out_of_service", "sinr_drop", "cell_reselection", "handover_success"):
            self.assertIn(code, EVENT_TYPE)


if __name__ == "__main__":
    unittest.main()
