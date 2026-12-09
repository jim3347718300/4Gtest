"""网络性能探测解析测试（不访问真实网络 / 设备）。"""

from __future__ import annotations

import unittest

from collector.adb_client import AdbClient
from collector.network_probe import (
    DEFAULT_PING_HOST,
    PING_HOST_PRESETS,
    AdbNetworkProbe,
    parse_curl_speed,
    parse_ping_output,
)


class NetworkProbeParseTest(unittest.TestCase):
    def test_parse_ping_with_loss_and_rtt(self) -> None:
        text = (
            "PING 223.5.5.5 (223.5.5.5) 56(84) bytes of data.\n"
            "64 bytes from 223.5.5.5: icmp_seq=1 ttl=118 time=20.1 ms\n"
            "64 bytes from 223.5.5.5: icmp_seq=2 ttl=118 time=22.3 ms\n"
            "\n--- 223.5.5.5 ping statistics ---\n"
            "4 packets transmitted, 3 received, 25% packet loss, time 3004ms\n"
            "rtt min/avg/max/mdev = 20.100/21.200/22.300/0.900 ms\n"
        )
        result = parse_ping_output(text, host="223.5.5.5")
        self.assertTrue(result.ok)
        self.assertEqual((result.sent, result.received), (4, 3))
        self.assertEqual(result.loss_percent, 25.0)
        self.assertEqual(result.avg_ms, 21.2)
        self.assertEqual(result.min_ms, 20.1)

    def test_parse_ping_without_statistics_is_error(self) -> None:
        result = parse_ping_output("ping: unknown host", host="bad")
        self.assertFalse(result.ok)
        self.assertIn("未解析", result.error)

    def test_parse_curl_speed(self) -> None:
        result = parse_curl_speed("1250000 10000000\n", "download")
        self.assertTrue(result.ok)
        self.assertEqual(result.mbps, 10.0)
        self.assertEqual(result.bytes_transferred, 10000000)

    def test_probe_uses_injected_command_runner(self) -> None:
        commands: list[str] = []

        def runner(command: str) -> tuple[bool, str]:
            commands.append(command)
            if command.startswith("ping "):
                return True, "2 packets transmitted, 2 received, 0% packet loss\nrtt min/avg/max = 10/20/30 ms"
            if "speed_download" in command:
                return True, "1250000 1000000"
            return True, "625000 500000"

        probe = AdbNetworkProbe(AdbClient("adb.exe"), command_runner=runner, allow_host_fallback=False)
        self.assertEqual(probe.ping("223.5.5.5", count=2).avg_ms, 20.0)
        self.assertEqual(probe.download().mbps, 10.0)
        self.assertEqual(probe.upload().mbps, 5.0)
        self.assertEqual(len(commands), 3)


class PingHostPresetTest(unittest.TestCase):
    """「Ping 目标」下拉里的国内预置目标：只放 IPv4，手机侧不依赖 DNS 解析。"""

    def test_presets_are_unique_ipv4_with_default(self) -> None:
        hosts = [host for host, _note in PING_HOST_PRESETS]
        self.assertGreaterEqual(len(hosts), 10)
        self.assertEqual(len(hosts), len(set(hosts)))
        self.assertIn(DEFAULT_PING_HOST, hosts)
        for host, note in PING_HOST_PRESETS:
            self.assertRegex(host, r"^\d{1,3}(?:\.\d{1,3}){3}$")
            self.assertTrue(note.strip(), host)

    def test_presets_cover_public_and_carrier_dns(self) -> None:
        hosts = {host for host, _note in PING_HOST_PRESETS}
        # 公共 DNS：阿里 / 腾讯 / 百度 / 114 / CNNIC
        for host in ("223.5.5.5", "119.29.29.29", "180.76.76.76", "114.114.115.115", "210.2.4.8"):
            self.assertIn(host, hosts)
        # 三大运营商各至少一个
        self.assertTrue(any(host.startswith("211.136.") for host in hosts))  # 移动
        self.assertTrue(
            any(host.startswith(("202.96.128.", "61.139.2.", "218.2.135.")) for host in hosts)  # 电信
        )
        self.assertIn("218.30.19.40", hosts)  # 联通


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
