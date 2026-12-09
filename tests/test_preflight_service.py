"""执行前自检单测：设备、号码、通话状态与点位范围。"""

from __future__ import annotations

import unittest
from pathlib import Path

from collector.adb_client import AdbClient
from services.preflight_service import run_preflight
from tests.collector_fixtures import DEVICES_MULTI_TEXT, FakeRunner


class _FakeDialer:
    def __init__(self, state: int | None = 0) -> None:
        self.state = state
        self.dialed: list[str] = []
        self.hung_up = 0

    def call_state(self) -> int | None:
        return self.state

    def dial(self, number: str) -> bool:
        self.dialed.append(number)
        return True

    def hangup(self) -> bool:
        self.hung_up += 1
        return True


class _FakeCollect:
    def __init__(self, runner: FakeRunner) -> None:
        self.client = AdbClient(Path("adb.exe"), runner=runner)


class _FakeService:
    def __init__(self, runner: FakeRunner, state: int | None = 0) -> None:
        self.collect_service = _FakeCollect(runner)
        self.voice_dialer = _FakeDialer(state)


class PreflightServiceTest(unittest.TestCase):
    def test_all_checks_pass(self) -> None:
        service = _FakeService(FakeRunner())
        report = run_preflight(
            service,
            point_count=2,
            call_number="10086",
            voice_loops=5,
            ping_host="223.5.5.5",
        )
        self.assertTrue(report.ok, report.as_text())
        self.assertEqual(report.serial, "10AE4Q0LL6006KX")
        self.assertEqual(report.call_state, 0)
        self.assertEqual(report.warnings, ())

    def test_bad_number_and_busy_phone_are_blocking(self) -> None:
        service = _FakeService(FakeRunner(), state=2)
        report = run_preflight(
            service,
            point_count=0,
            call_number="abc",
            voice_loops=5,
            ping_host="223.5.5.5",
        )
        self.assertFalse(report.ok)
        keys = {item.key for item in report.blocking_issues}
        self.assertIn("number", keys)
        self.assertIn("call_state", keys)
        self.assertIn("points", keys)

    def test_multi_devices_without_serial_is_blocking_but_serial_resolves(self) -> None:
        # 两台 USB 设备无法自动选择；WiFi+USB 时服务层会优先 USB，因此这里构造双 USB。
        devices_text = DEVICES_MULTI_TEXT.replace("10.141.243.139:5555", "10AE4Q0LL6007KX")
        runner = FakeRunner(devices_text=devices_text)
        service = _FakeService(runner)
        report = run_preflight(
            service,
            point_count=1,
            call_number="10086",
            voice_loops=1,
        )
        self.assertFalse(report.ok)
        self.assertIn("device", {item.key for item in report.blocking_issues})

        report = run_preflight(
            service,
            point_count=1,
            call_number="10086",
            voice_loops=1,
            serial="10AE4Q0LL6006KX",
        )
        self.assertTrue(report.ok, report.as_text())
        self.assertEqual(report.serial, "10AE4Q0LL6006KX")

    def test_missing_service_is_blocking(self) -> None:
        report = run_preflight(None, point_count=1, call_number="10086", voice_loops=1)
        self.assertFalse(report.ok)
        self.assertEqual(report.items[0].key, "service")

    def test_ping_host_is_only_warning(self) -> None:
        service = _FakeService(FakeRunner())
        report = run_preflight(
            service,
            point_count=1,
            call_number="10086",
            voice_loops=1,
            ping_host="bad host",
        )
        self.assertTrue(report.ok)
        self.assertIn("ping_host", {item.key for item in report.warnings})


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
