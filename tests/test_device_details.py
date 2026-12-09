"""设备信息（硬件 / 电池 / 系统）解析单测：全部用真实 adb 报文裁剪版。"""

from __future__ import annotations

import unittest
from datetime import datetime
from pathlib import Path

from collector.adb_client import AdbClient
from collector.device_details import (
    BATTERY_FIELDS,
    HARDWARE_FIELDS,
    SYSTEM_FIELDS,
    DeviceDetails,
    DeviceDetailsInspector,
    abi_arch,
    build_details,
    parse_battery,
    parse_capacity_mah,
    parse_df,
    parse_meminfo,
    parse_refresh_hz,
    parse_system_shell,
    parse_wm_density,
    parse_wm_size,
)
from services.device_service import DeviceService
from tests.collector_fixtures import (
    BATTERY_TEXT,
    CAPACITY_TEXT,
    DF_TEXT,
    DEVICES_TEXT,
    DISPLAY_TEXT,
    FakeRunner,
    MEMINFO_TEXT,
    WM_TEXT,
    load_fixture,
)

PROPS_TEXT = load_fixture("getprop_vivo_v2309a.txt")


class BatteryParseTest(unittest.TestCase):
    def test_full_dumpsys_battery(self) -> None:
        info = parse_battery(BATTERY_TEXT, capacity_mah=5000)
        self.assertEqual(info.status, "已充满")
        self.assertEqual(info.health, "良好")
        self.assertEqual(info.plugged, "USB")  # Android 12+ 只有 `USB powered: true`
        self.assertEqual(info.level, 100)
        self.assertEqual(info.percent_text, "100 %")
        self.assertEqual(info.voltage_text, "4.408 V")
        self.assertEqual(info.temperature_text, "34.1 °C")
        self.assertEqual(info.technology, "Li-poly")
        self.assertEqual(info.capacity_text, "5000 mAh")

    def test_numeric_plugged_wins(self) -> None:
        info = parse_battery("  plugged: 1\n  level: 42\n")
        self.assertEqual(info.plugged, "交流电")
        self.assertEqual(info.level, 42)
        self.assertIsNone(info.voltage_text)
        self.assertIsNone(info.temperature_text)

    def test_empty_or_unknown_fields(self) -> None:
        info = parse_battery("")
        self.assertIsNone(info.status)
        self.assertIsNone(info.level)
        self.assertIsNone(info.percent_text)
        info = parse_battery("  status: 99\n  health: 42\n")
        self.assertEqual(info.status, "99")
        self.assertEqual(info.health, "42")

    def test_capacity_units(self) -> None:
        self.assertEqual(parse_capacity_mah("5000000\n"), 5000)
        self.assertEqual(parse_capacity_mah("5000"), 5000)
        self.assertIsNone(parse_capacity_mah(""))  # 部分机型没有这个节点
        self.assertIsNone(parse_capacity_mah("0"))
        self.assertIsNone(parse_capacity_mah("123"))  # 明显不是手机电池


class MemoryStorageParseTest(unittest.TestCase):
    def test_meminfo(self) -> None:
        memory = parse_meminfo(MEMINFO_TEXT)
        self.assertEqual(memory.total_kb, 15690752)
        self.assertEqual(memory.available_kb, 4096000)
        self.assertEqual(memory.used_kb, 11594752)

    def test_meminfo_falls_back_to_memfree(self) -> None:
        memory = parse_meminfo("MemTotal: 1000 kB\nMemFree: 400 kB\n")
        self.assertEqual(memory.available_kb, 400)
        self.assertEqual(memory.used_kb, 600)

    def test_meminfo_missing(self) -> None:
        memory = parse_meminfo("")
        self.assertIsNone(memory.total_kb)
        self.assertIsNone(memory.used_kb)

    def test_df_prefers_data_mount(self) -> None:
        text = DF_TEXT.replace(
            "/dev/block/dm-43",
            "/dev/block/dm-1 1000 500 500 50% /\n/dev/block/dm-43",
        )
        storage = parse_df(text)
        self.assertEqual(storage.total_kb, 983531520)
        self.assertEqual(storage.used_kb, 517734400)

    def test_df_falls_back_to_first_row(self) -> None:
        storage = parse_df(
            "Filesystem 1K-blocks Used Available Use% Mounted on\n"
            "/dev/block/dm-1 1000 400 600 40% /system\n"
        )
        self.assertEqual(storage.total_kb, 1000)
        self.assertEqual(storage.used_kb, 400)

    def test_df_empty(self) -> None:
        storage = parse_df("")
        self.assertIsNone(storage.total_kb)


class DisplaySystemParseTest(unittest.TestCase):
    def test_wm_size_and_density(self) -> None:
        self.assertEqual(parse_wm_size(WM_TEXT), (1260, 2800))
        self.assertEqual(parse_wm_size(""), (None, None))
        self.assertEqual(parse_wm_density(WM_TEXT), 452)
        self.assertIsNone(parse_wm_density(""))

    def test_refresh_hz_patterns(self) -> None:
        self.assertEqual(parse_refresh_hz(DISPLAY_TEXT), 120.0)
        self.assertEqual(parse_refresh_hz("renderFrameRate=90.0"), 90.0)
        self.assertEqual(parse_refresh_hz("mode: 60 fps"), 60.0)
        self.assertIsNone(parse_refresh_hz("mRefreshRate=0.0"))
        self.assertIsNone(parse_refresh_hz(""))

    def test_system_shell_markers(self) -> None:
        arch, kernel = parse_system_shell(WM_TEXT)
        self.assertEqual(arch, "aarch64")
        self.assertEqual(kernel, "6.1.172-android14-11-maybe-dirty")
        self.assertEqual(parse_system_shell(""), (None, None))

    def test_abi_arch(self) -> None:
        self.assertEqual(abi_arch("arm64-v8a,armeabi-v7a"), "aarch64")
        self.assertEqual(abi_arch("armeabi-v7a"), "arm")
        self.assertEqual(abi_arch("riscv64"), "riscv64")
        self.assertIsNone(abi_arch(""))
        self.assertIsNone(abi_arch(None))



class BuildDetailsTest(unittest.TestCase):
    def _props(self) -> dict[str, str]:
        props: dict[str, str] = {}
        for line in PROPS_TEXT.splitlines():
            if not line.startswith("["):
                continue
            key, _, rest = line[1:].partition("]: [")
            props[key] = rest.rstrip("]")
        return props

    def _details(self, **overrides) -> DeviceDetails:
        kwargs = {
            "battery_text": BATTERY_TEXT,
            "meminfo_text": MEMINFO_TEXT,
            "df_text": DF_TEXT,
            "system_text": WM_TEXT,
            "display_text": DISPLAY_TEXT,
            "capacity_text": CAPACITY_TEXT,
            "captured_at": datetime(2026, 12, 8, 9, 30, 0),
        }
        kwargs.update(overrides)
        return build_details("ABC123", self._props(), **kwargs)

    def test_hardware_section(self) -> None:
        hardware = self._details().hardware
        self.assertEqual(hardware["品牌"], "vivo")
        self.assertEqual(hardware["型号"], "V2309A")
        self.assertEqual(hardware["硬件"], "mt6989")
        self.assertEqual(hardware["支持的 ABI"], "arm64-v8a,armeabi-v7a,armeabi")
        self.assertEqual(hardware["ID"], "CP2A.260605.016")
        self.assertEqual(hardware["产品 / 设备"], "PD2309")
        self.assertEqual(hardware["基带"], "MOLY.NR16.R2.MP3.TC19.PR1.SP.V1.P245")
        self.assertNotIn("序列", hardware)  # 该机型读不到序列号，界面显示「—」
        self.assertEqual(hardware["屏幕分辨率"], "1260 X 2800 pixels")
        self.assertEqual(hardware["屏幕像素密度"], "452 dpi")
        self.assertEqual(hardware["屏幕最高帧率"], "120 Hz")
        self.assertEqual(hardware["屏幕尺寸"], "6.79 inches")
        self.assertEqual(hardware["内存 已用/全部"], "11.06/14.96 GB")
        self.assertEqual(hardware["存储 已用/全部"], "493.75/937.97 GB")

    def test_battery_and_system_sections(self) -> None:
        details = self._details()
        self.assertEqual(details.battery["状态"], "已充满")
        self.assertEqual(details.battery["电源"], "USB")
        self.assertEqual(details.battery["电池容量"], "5000 mAh")
        self.assertEqual(details.system["SDK_INT"], "37")
        self.assertEqual(details.system["RELEASE"], "17")
        self.assertEqual(details.system["VERSION NAME"], "CINNAMON_BUN")
        self.assertEqual(details.system["OS ARCHITECTURE"], "aarch64")
        self.assertEqual(details.system["OS VERSION"], "6.1.172-android14-11-maybe-dirty")
        self.assertEqual(details.system["JAVA VM"], "ART 2.1.0")
        self.assertNotIn("BOOTLOADER", details.system)  # unknown 视为缺失

    def test_sections_and_accessors(self) -> None:
        details = self._details()
        self.assertEqual([name for name, _rows in details.sections], ["硬件", "电池", "系统"])
        self.assertEqual(details.serial, "ABC123")
        self.assertEqual(details.captured_at, "2026-12-08 09:30:00")
        self.assertEqual(details.value("硬件", "型号"), "V2309A")
        self.assertEqual(details.value("系统", "不存在"), "—")
        self.assertEqual(details.value("没有这一组", "型号"), "—")
        for fields, rows in (
            (HARDWARE_FIELDS, details.hardware),
            (BATTERY_FIELDS, details.battery),
            (SYSTEM_FIELDS, details.system),
        ):
            extra = set(rows) - set(fields)
            self.assertFalse(extra, f"多出未声明的字段：{extra}")

    def test_missing_reports_do_not_raise(self) -> None:
        details = self._details(
            battery_text="",
            meminfo_text="",
            df_text="",
            system_text="",
            display_text="",
            capacity_text="",
        )
        self.assertNotIn("屏幕分辨率", details.hardware)
        self.assertNotIn("内存 已用/全部", details.hardware)
        self.assertEqual(details.battery, {})
        self.assertEqual(details.system["SDK_INT"], "37")
        self.assertEqual(details.system["OS ARCHITECTURE"], "aarch64")  # 无 uname 时退回 ABI



class DeviceDetailsInspectorTest(unittest.TestCase):
    def test_collect_uses_readonly_shell_commands(self) -> None:
        runner = FakeRunner(props_text=PROPS_TEXT)
        inspector = DeviceDetailsInspector(AdbClient(Path("adb.exe"), runner=runner))
        serial = DEVICES_TEXT.splitlines()[1].split()[0]
        details = inspector.collect(serial)
        self.assertEqual(details.serial, serial)
        self.assertEqual(details.hardware["型号"], "V2309A")
        self.assertEqual(details.battery["状态"], "已充满")
        self.assertEqual(details.system["OS ARCHITECTURE"], "aarch64")
        commands = [" ".join(call) for call in runner.calls]
        joined = "\n".join(commands)
        for expected in ("shell getprop", "shell dumpsys battery", "shell df -k /data"):
            self.assertIn(expected, joined)
        self.assertFalse(
            any("settings put" in call or "am start" in call or "input " in call for call in commands),
            "设备信息采集不允许写手机状态",
        )


class DeviceServiceDetailsTest(unittest.TestCase):
    def _service(self) -> tuple[DeviceService, FakeRunner]:
        runner = FakeRunner(props_text=PROPS_TEXT)
        return DeviceService(AdbClient(Path("adb.exe"), runner=runner)), runner

    def test_service_details(self) -> None:
        service, _runner = self._service()
        serial = DEVICES_TEXT.splitlines()[1].split()[0]
        details = service.details(serial)
        self.assertIsInstance(details, DeviceDetails)
        self.assertEqual(details.hardware["品牌"], "vivo")

    def test_service_details_requires_serial(self) -> None:
        service, _runner = self._service()
        with self.assertRaises(ValueError):
            service.details("  ")


if __name__ == "__main__":
    unittest.main()

