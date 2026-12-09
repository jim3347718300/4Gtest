"""adb 封装 / 设备发现 / 批量命令测试（全部用假进程，不接触真机）。"""

from __future__ import annotations

import unittest

from collector.adb_client import AdbClient
from collector.command_batch import CommandBatch
from collector.device import DeviceInspector, WirelessConnector, list_devices, parse_devices
from collector.errors import (
    AdbCommandError,
    DeviceNotFoundError,
    DeviceUnauthorizedError,
)
from tests.collector_fixtures import (
    DEVICES_MULTI_TEXT,
    DEVICES_TEXT,
    DEVICES_UNAUTHORIZED_TEXT,
    FakeRunner,
    load_fixture,
)


class AdbClientTest(unittest.TestCase):
    def test_shell_uses_serial(self) -> None:
        runner = FakeRunner(registry_text="x")
        client = AdbClient("adb", "SER123", runner=runner)
        client.shell("dumpsys telephony.registry")
        self.assertEqual(runner.calls[0][1:], ["-s", "SER123", "shell", "dumpsys telephony.registry"])

    def test_timeout_then_retry_success(self) -> None:
        runner = FakeRunner(timeout_times=1)
        client = AdbClient("adb", runner=runner, retry=1)
        result = client.run(["version"], timeout_s=1.0)
        self.assertTrue(result.ok)
        attempts = [call for call in runner.calls if "reconnect" not in call]
        self.assertEqual(len(attempts), 2)

    def test_timeout_exhausted(self) -> None:
        runner = FakeRunner(timeout_times=2)
        client = AdbClient("adb", runner=runner, retry=1)
        result = client.run(["version"], timeout_s=0.1)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, -1)
        self.assertIn("timeout", result.err)

    def test_check_raises_domain_error(self) -> None:
        runner = FakeRunner(registry_error="error: device offline")
        client = AdbClient("adb", runner=runner, retry=0)
        with self.assertRaises(AdbCommandError):
            client.run(["shell", "dumpsys telephony.registry"], retry=0, check=True)

    def test_require_device_unauthorized(self) -> None:
        client = AdbClient("adb", runner=FakeRunner(devices_text=DEVICES_UNAUTHORIZED_TEXT))
        with self.assertRaises(DeviceUnauthorizedError):
            client.require_device()

    def test_require_device_empty(self) -> None:
        client = AdbClient("adb", runner=FakeRunner(devices_text="List of devices attached\n"))
        with self.assertRaises(DeviceNotFoundError):
            client.require_device()

    def test_require_device_prefers_usb(self) -> None:
        client = AdbClient("adb", runner=FakeRunner(devices_text=DEVICES_MULTI_TEXT))
        self.assertEqual(client.require_device(), "10AE4Q0LL6006KX")
        self.assertEqual(client.serial, "10AE4Q0LL6006KX")

    def test_require_device_explicit_missing(self) -> None:
        client = AdbClient("adb", "NOT-THERE", runner=FakeRunner())
        with self.assertRaises(DeviceNotFoundError):
            client.require_device()


class CommandBatchTest(unittest.TestCase):
    def test_build_contains_markers(self) -> None:
        text = CommandBatch().build({"a": "echo 1", "b": "echo 2"})
        self.assertIn("@@FG:a:BEGIN", text)
        self.assertIn("@@FG:b:END", text)
        self.assertIn("echo 1", text)

    def test_parse_roundtrip(self) -> None:
        batch = CommandBatch()
        raw = "\n".join(
            [
                "@@FG:registry:BEGIN",
                "line1",
                "line2",
                "@@FG:registry:END",
                "@@FG:props:BEGIN",
                "[ro.product.model]: [V2309A]",
                "@@FG:props:END",
            ]
        )
        parsed = batch.parse(raw, ["registry", "props"])
        self.assertEqual(parsed["registry"], "line1\nline2")
        self.assertEqual(parsed["props"], "[ro.product.model]: [V2309A]")

    def test_missing_segment_returns_blank(self) -> None:
        self.assertEqual(CommandBatch().parse("noise", ["registry"])["registry"], "")

    def test_run_uses_single_shell_call(self) -> None:
        runner = FakeRunner()
        client = AdbClient("adb", runner=runner)
        CommandBatch().run(client, {"a": "echo 1"}, timeout_s=5.0)
        self.assertEqual(len(runner.calls), 1)
        self.assertIn("shell", runner.calls[0])


class DeviceTest(unittest.TestCase):
    def test_parse_devices(self) -> None:
        entries = parse_devices(DEVICES_MULTI_TEXT)
        self.assertEqual(len(entries), 2)
        self.assertFalse(entries[0].is_wireless)
        self.assertTrue(entries[1].is_wireless)
        self.assertIn("V2309A", entries[0].describe())
        self.assertIn("WiFi", entries[1].describe())

    def test_parse_devices_skips_headers(self) -> None:
        self.assertEqual(parse_devices("List of devices attached\n\n"), [])
        self.assertEqual(parse_devices("* daemon started"), [])

    def test_list_devices(self) -> None:
        client = AdbClient("adb", runner=FakeRunner(devices_text=DEVICES_TEXT))
        self.assertEqual([e.serial for e in list_devices(client)], ["10AE4Q0LL6006KX"])

    def test_device_info(self) -> None:
        client = AdbClient(
            "adb", "SER", runner=FakeRunner(props_text=load_fixture("getprop_vivo_v2309a.txt"))
        )
        info = DeviceInspector(client).info()
        self.assertEqual(info.manufacturer, "vivo")
        self.assertEqual(info.model, "V2309A")
        self.assertEqual(info.sdk, 37)
        self.assertEqual(info.sim_operator_numeric, "46000")
        self.assertEqual(info.network_type, "LTE")
        self.assertFalse(info.wireless)

    def test_wlan_ip(self) -> None:
        client = AdbClient("adb", runner=FakeRunner())
        self.assertEqual(WirelessConnector(client).wlan_ip(), "10.141.243.139")

    def test_mdns_endpoints(self) -> None:
        client = AdbClient("adb", runner=FakeRunner())
        endpoints = WirelessConnector(client).mdns_endpoints()
        self.assertEqual(len(endpoints), 1)
        self.assertEqual(endpoints[0].serial, "10.141.243.139:5555")
        self.assertEqual(endpoints[0].source, "mdns")

    def test_resolve_prefers_mdns(self) -> None:
        client = AdbClient("adb", runner=FakeRunner())
        endpoint = WirelessConnector(client).resolve()
        assert endpoint is not None
        self.assertEqual(endpoint.serial, "10.141.243.139:5555")

    def test_enable_wireless(self) -> None:
        runner = FakeRunner(devices_text=DEVICES_MULTI_TEXT)
        client = AdbClient("adb", runner=runner)
        endpoint = WirelessConnector(client).enable(wait_s=0.0, attempts=1)
        self.assertEqual(endpoint.serial, "10.141.243.139:5555")
        self.assertEqual(endpoint.source, "tcpip")
        joined = [" ".join(call) for call in runner.calls]
        self.assertTrue(any("tcpip 5555" in line for line in joined))
        self.assertTrue(any("connect 10.141.243.139:5555" in line for line in joined))


if __name__ == "__main__":
    unittest.main()

