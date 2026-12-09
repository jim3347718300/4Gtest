"""设备连接单测：WiFi 连接 / 断开 / USB 转 WiFi。"""

from __future__ import annotations

import unittest
from pathlib import Path

from collector.adb_client import AdbClient
from services.device_service import DeviceService
from tests.collector_fixtures import DEVICES_MULTI_TEXT, FakeRunner


def make_service(**runner_kwargs) -> tuple[DeviceService, FakeRunner]:
    runner = FakeRunner(**runner_kwargs)
    return DeviceService(AdbClient(Path("adb.exe"), runner=runner)), runner


class DeviceConnectionTest(unittest.TestCase):
    def test_connect_wireless_validates_and_returns_message(self) -> None:
        service, runner = make_service()
        message = service.connect_wireless("10.141.243.139:5555")
        self.assertIn("connected", message)
        self.assertTrue(
            any("connect 10.141.243.139:5555" in " ".join(call) for call in runner.calls)
        )
        with self.assertRaises(ValueError):
            service.connect_wireless("not-an-endpoint")
        with self.assertRaises(ValueError):
            service.connect_wireless("10.1.1.1:99999")

    def test_disconnect_usb_only_hints_unplug(self) -> None:
        service, _runner = make_service()
        message = service.disconnect("10AE4Q0LL6006KX")
        self.assertIn("拔掉数据线", message)

    def test_disconnect_wireless_calls_adb(self) -> None:
        service, runner = make_service()
        message = service.disconnect("10.141.243.139:5555")
        self.assertIn("10.141.243.139:5555", message)
        self.assertTrue(
            any("disconnect 10.141.243.139:5555" in " ".join(call) for call in runner.calls)
        )
        with self.assertRaises(ValueError):
            service.disconnect("")

    def test_enable_wireless_switches_to_tcpip_endpoint(self) -> None:
        service, runner = make_service(devices_text=DEVICES_MULTI_TEXT)
        endpoint = service.enable_wireless("10AE4Q0LL6006KX", wait_s=0)
        self.assertEqual(endpoint.serial, "10.141.243.139:5555")
        joined = [" ".join(call) for call in runner.calls]
        self.assertTrue(any(call.endswith(" tcpip 5555") for call in joined))
        self.assertTrue(
            any(call.endswith(" connect 10.141.243.139:5555") for call in joined)
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
