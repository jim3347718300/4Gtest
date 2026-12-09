"""设备扫描单测：设备档案、实时信号、异常降级（假 adb 进程）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from collector.adb_client import AdbClient
from collector.errors import CollectorError
from collector.parsers.cellinfo_json import parse_cell_dump
from db.models import operator_display_name
from services.device_service import (
    DeviceService,
    SignalSnapshot,
    is_wireless_serial,
    rsrp_quality,
)
from tests.collector_fixtures import (
    DEVICES_MULTI_TEXT,
    DEVICES_TEXT,
    DEVICES_UNAUTHORIZED_TEXT,
    FakeRunner,
    load_fixture,
)

PROPS_TEXT = load_fixture("getprop_vivo_v2309a.txt")


def make_service(**runner_kwargs) -> tuple[DeviceService, FakeRunner]:
    runner = FakeRunner(**runner_kwargs)
    return DeviceService(AdbClient(Path("adb.exe"), runner=runner)), runner


class SignalQualityTest(unittest.TestCase):
    def test_rsrp_quality_levels(self) -> None:
        self.assertEqual(rsrp_quality(-80)[0], "优")
        self.assertEqual(rsrp_quality(-90)[0], "良")
        self.assertEqual(rsrp_quality(-100)[0], "中")
        self.assertEqual(rsrp_quality(-110)[0], "弱")
        self.assertEqual(rsrp_quality(-130)[0], "极弱")
        self.assertEqual(rsrp_quality(None)[1], 0)

    def test_wireless_serial_detection(self) -> None:
        self.assertTrue(is_wireless_serial("10.141.243.139:5555"))
        self.assertFalse(is_wireless_serial("10AE4Q0LL6006KX"))
        self.assertFalse(is_wireless_serial("emulator-5554"))


class DeviceScanTest(unittest.TestCase):
    def test_scan_reads_profile_and_live_signal(self) -> None:
        service, _runner = make_service(
            registry_text=load_fixture("registry_lte_open.txt"), props_text=PROPS_TEXT
        )
        profiles = service.scan()
        self.assertEqual(len(profiles), 1)
        profile = profiles[0]
        self.assertEqual(profile.serial, DEVICES_TEXT.splitlines()[1].split()[0])
        self.assertTrue(profile.online)
        self.assertFalse(profile.wireless)
        self.assertEqual(profile.link_label, "USB")
        self.assertIn("V2309A", profile.label)
        self.assertEqual(profile.android, "17")
        self.assertEqual(profile.sdk, 37)
        self.assertEqual(profile.operator, "中国联通")
        self.assertEqual(profile.network_type, "4G")
        self.assertEqual(profile.error, "")
        self.assertIsNotNone(profile.signal)
        signal = profile.signal
        self.assertEqual(signal.pci, 42)
        self.assertEqual(signal.band, "B3")
        self.assertAlmostEqual(signal.rsrp, -95.0)
        self.assertEqual(signal.neighbor_count, 1)
        self.assertIn("中国联通", signal.operator_label)
        self.assertIn("RSRP", signal.as_metrics_text())
        self.assertIn("dBm", profile.rsrp_text)
        self.assertIn("4G", profile.network_text)

    def test_scan_marks_unauthorized_device(self) -> None:
        service, _runner = make_service(devices_text=DEVICES_UNAUTHORIZED_TEXT)
        profile = service.scan()[0]
        self.assertFalse(profile.online)
        self.assertEqual(profile.state_label, "未授权")
        self.assertIsNone(profile.signal)
        self.assertIn("未授权", profile.error)

    def test_registry_failure_degrades_to_profile_only(self) -> None:
        service, _runner = make_service(
            registry_text="", props_text=PROPS_TEXT, registry_error="Permission Denial"
        )
        profile = service.scan()[0]
        self.assertIsNone(profile.signal)
        self.assertIn("Permission Denial", profile.error)
        self.assertIn("V2309A", profile.label)

    def test_operator_falls_back_to_getprop(self) -> None:
        service, _runner = make_service(registry_text="", props_text=PROPS_TEXT)
        profile = service.scan()[0]
        self.assertIsNone(profile.signal)
        self.assertEqual(profile.operator, "中国移动")  # 46000

    def test_operator_display_handles_cbnet_and_unknown_plmn(self) -> None:
        self.assertEqual(operator_display_name("cbnet"), "中国广电")
        self.assertEqual(operator_display_name("other", plmn="46015"), "其他（46015）")
        self.assertEqual(operator_display_name(None, "中国广电", "46015"), "中国广电")
        self.assertEqual(operator_display_name("other"), "其他")
        self.assertEqual(
            SignalSnapshot(captured_at="2026-12-09 10:00:00", operator_code="cbnet").operator_label,
            "中国广电",
        )
        self.assertEqual(
            SignalSnapshot(
                captured_at="2026-12-09 10:00:00",
                operator_code="other",
                plmn="46099",
            ).operator_label,
            "其他（46099）",
        )

    def test_scan_wireless_device(self) -> None:
        service, _runner = make_service(
            devices_text=DEVICES_MULTI_TEXT,
            registry_text=load_fixture("registry_lte_open.txt"),
            props_text=PROPS_TEXT,
        )
        profiles = service.scan()
        self.assertEqual([profile.link_label for profile in profiles], ["USB", "WiFi"])
        self.assertTrue(profiles[1].wireless)

    def test_profile_lookup(self) -> None:
        service, _runner = make_service(
            registry_text=load_fixture("registry_lte_open.txt"), props_text=PROPS_TEXT
        )
        self.assertIsNone(service.profile("not-exist"))
        profile = service.profile("10AE4Q0LL6006KX", with_signal=False)
        self.assertIsNotNone(profile)
        self.assertIsNone(profile.signal)
        self.assertIn("V2309A", profile.label)
        self.assertTrue(service.is_online("10AE4Q0LL6006KX"))
        self.assertFalse(service.is_online("not-exist"))

    def test_signal_raises_when_registry_fails(self) -> None:
        service, _runner = make_service(registry_error="adb: device offline")
        with self.assertRaises(CollectorError):
            service.signal("10AE4Q0LL6006KX")


class MetricsWithCellDumpTest(unittest.TestCase):
    """DeviceService.metrics 接入辅助 APK：真实标识/邻区覆盖打码字段。"""

    SERIAL = "10AE4Q0LL6006KX"

    def test_metrics_merges_apk_identity_and_neighbors(self) -> None:
        service, _runner = make_service(
            registry_text=load_fixture("registry_vivo_v2309a.txt"), props_text=PROPS_TEXT
        )
        masked = service.metrics(self.SERIAL)
        dump = parse_cell_dump(load_fixture("cellinfo_dump.json"))
        merged = service.metrics(self.SERIAL, cell_dump=dump)

        self.assertIsNotNone(masked)
        self.assertIsNotNone(merged)
        assert masked is not None and merged is not None
        self.assertIsNone(masked.pci)  # 真机 registry 的 CellIdentity 被打码
        self.assertEqual(merged.identity_source, "apk")
        self.assertEqual(merged.pci, 42)
        self.assertEqual(merged.ci, 139814401)
        self.assertEqual(merged.tac, 32160)
        self.assertEqual([item.pci for item in merged.neighbors], [43, 57])
        # 信号类字段仍以 registry 为准，不被 APK 的另一时刻读数覆盖
        self.assertEqual(merged.rsrp, masked.rsrp)
        self.assertEqual(merged.sinr, masked.sinr)

    def test_cell_dump_reports_reason_when_apk_disabled(self) -> None:
        runner = FakeRunner()
        service = DeviceService(AdbClient(Path("adb.exe"), runner=runner), use_apk=False)
        dump, error = service.cell_dump(self.SERIAL)
        self.assertIsNone(dump)
        self.assertIn("FG_USE_APK", error)
        self.assertEqual(runner.calls, [])


class ApkInitializationTest(unittest.TestCase):
    """新手机自动初始化：未装 -> 安装，已就绪 -> 跳过，失败 -> 可展示异常。"""

    SERIAL = "10AE4Q0LL6006KX"

    @staticmethod
    def _write_apk(base: Path) -> Path:
        apk = base / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk"
        apk.parent.mkdir(parents=True, exist_ok=True)
        apk.write_bytes(b"PK\x03\x04")
        return apk

    @staticmethod
    def _service(runner: FakeRunner, local_dir: Path) -> DeviceService:
        return DeviceService(
            AdbClient(Path("adb.exe"), runner=runner),
            local_apk_dir=local_dir,
        )

    def test_new_device_installs_latest_apk(self) -> None:
        runner = FakeRunner(apk_installed=False)
        with tempfile.TemporaryDirectory() as workdir:
            base = Path(workdir)
            apk = self._write_apk(base)
            result = self._service(runner, base).initialize_apk(self.SERIAL)

        self.assertEqual(result.action, "installed")
        self.assertTrue(result.installed)
        self.assertTrue(result.ready)
        self.assertEqual(result.apk_path, apk)
        self.assertIn("已安装", result.message)
        install_calls = [call for call in runner.calls if " install " in f" {' '.join(call)} "]
        self.assertEqual(len(install_calls), 1)
        self.assertIn("app-debug.apk", " ".join(install_calls[0]))

    def test_ready_device_is_not_reinstalled(self) -> None:
        runner = FakeRunner(apk_installed=True)
        with tempfile.TemporaryDirectory() as workdir:
            base = Path(workdir)
            self._write_apk(base)
            result = self._service(runner, base).initialize_apk(self.SERIAL)

        self.assertEqual(result.action, "ready")
        self.assertTrue(result.ready)
        self.assertFalse(any(" install " in f" {' '.join(call)} " for call in runner.calls))

    def test_install_failure_is_reported(self) -> None:
        runner = FakeRunner(
            apk_installed=False,
            apk_install_ok=False,
            apk_install_error="Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]",
        )
        with tempfile.TemporaryDirectory() as workdir:
            base = Path(workdir)
            self._write_apk(base)
            with self.assertRaises(CollectorError) as caught:
                self._service(runner, base).initialize_apk(self.SERIAL)

        self.assertIn("INSTALL_FAILED_UPDATE_INCOMPATIBLE", str(caught.exception))

    def test_missing_apk_raises_actionable_error(self) -> None:
        runner = FakeRunner(apk_installed=False)
        with tempfile.TemporaryDirectory() as workdir:
            with self.assertRaises(CollectorError) as caught:
                self._service(runner, Path(workdir)).initialize_apk(self.SERIAL)

        self.assertIn("未找到手机端 APK", str(caught.exception))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
