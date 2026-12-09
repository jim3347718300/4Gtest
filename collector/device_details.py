"""设备硬件 / 电池 / 系统信息（设备连接页「设备信息」Tab 的数据源）。

数据来源全部是 adb 只读命令，一次采集约 6 条 shell：

    getprop                                       品牌/型号/ABI/基带/构建号/Java VM
    dumpsys battery                               状态/健康/电源/电量/电压/温度/类型
    cat /proc/meminfo                             内存 已用/全部
    df -k /data                                   存储 已用/全部
    wm size; wm density; uname -m; uname -r       分辨率/像素密度/架构/内核
    cat /sys/class/power_supply/battery/...       电池设计容量（部分机型没有）
    dumpsys display | grep -m1 mRefreshRate       屏幕最高刷新率

字段一律用中文键（直接给界面渲染），拿不到就省略，界面显示「—」。
解析函数全部是纯函数，方便用真实报文做单测；Inspector 只负责跑 adb。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping

from collector.adb_client import AdbClient
from collector.device import DeviceInspector
from collector.errors import CollectorError
from db.models import TIME_FORMAT

# 电池状态码来自 android.os.BatteryManager
BATTERY_STATUS: dict[int, str] = {1: "未知", 2: "充电中", 3: "放电中", 4: "未充电", 5: "已充满"}
BATTERY_HEALTH: dict[int, str] = {
    1: "未知",
    2: "良好",
    3: "过热",
    4: "损坏",
    5: "过压",
    6: "未知故障",
    7: "过冷",
}
BATTERY_PLUGGED: dict[int, str] = {0: "电池", 1: "交流电", 2: "USB", 3: "无线", 4: "底座"}

# 界面按这个顺序渲染，服务层拿不到的键不返回
HARDWARE_FIELDS: tuple[str, ...] = (
    "品牌",
    "型号",
    "硬件",
    "支持的 ABI",
    "ID",
    "DISPLAY",
    "BOARD",
    "产品 / 设备",
    "基带",
    "序列",
    "屏幕尺寸",
    "屏幕分辨率",
    "屏幕像素密度",
    "屏幕最高帧率",
    "内存 已用/全部",
    "存储 已用/全部",
)
BATTERY_FIELDS: tuple[str, ...] = (
    "状态",
    "类型",
    "健康",
    "电源",
    "百分比",
    "电压",
    "温度",
    "电池容量",
)
SYSTEM_FIELDS: tuple[str, ...] = (
    "SDK_INT",
    "RELEASE",
    "VERSION NAME",
    "BOOTLOADER",
    "JAVA VM",
    "OS ARCHITECTURE",
    "OS VERSION",
    "安全补丁",
)

_BATTERY_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_ ]*?)\s*:\s*(.*?)\s*$")
_MEM_LINE = re.compile(r"^(MemTotal|MemAvailable|MemFree):\s*(\d+)\s*kB", re.IGNORECASE)
_DF_LINE = re.compile(r"(\d+)\s+(\d+)\s+(\d+)\s+\d+%\s+(/\S+)")
_WM_SIZE = re.compile(r"(?:Override|Physical) size:\s*(\d+)\s*x\s*(\d+)", re.IGNORECASE)
_WM_DENSITY = re.compile(r"(?:Override|Physical) density:\s*(\d+)", re.IGNORECASE)
_REFRESH = (
    re.compile(r"mRefreshRate=([0-9]+(?:\.[0-9]+)?)"),
    re.compile(r"renderFrameRate=([0-9]+(?:\.[0-9]+)?)"),
    re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*fps", re.IGNORECASE),
)
_DIGITS = re.compile(r"\d+")

# wm / uname 一条命令拿三样东西，用标记切开，避免依赖输出顺序猜字段
SYSTEM_SHELL = "wm size; wm density; echo __ARCH__; uname -m; echo __KERNEL__; uname -r"
CAPACITY_SHELL = "cat /sys/class/power_supply/battery/charge_full_design"
REFRESH_SHELL = 'dumpsys display | grep -m1 -E "mRefreshRate|renderFrameRate"'
SHELL_TIMEOUT_S = 8.0



# ---------------------------------------------------------------------------
# 解析：电池
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BatteryInfo:
    """dumpsys battery 的展示值（字段缺失就是 None）。"""

    status: str | None = None
    health: str | None = None
    plugged: str | None = None
    level: int | None = None
    scale: int | None = None
    voltage_mv: int | None = None
    temperature_c: float | None = None
    technology: str | None = None
    capacity_mah: float | None = None

    @property
    def percent_text(self) -> str | None:
        if self.level is None:
            return None
        return f"{self.level:g} %"

    @property
    def voltage_text(self) -> str | None:
        if self.voltage_mv is None:
            return None
        return f"{self.voltage_mv / 1000.0:.3f} V"

    @property
    def temperature_text(self) -> str | None:
        if self.temperature_c is None:
            return None
        return f"{self.temperature_c:.1f} °C"

    @property
    def capacity_text(self) -> str | None:
        if self.capacity_mah is None:
            return None
        return f"{self.capacity_mah:g} mAh"


def parse_battery_fields(text: str) -> dict[str, str]:
    """`status: 5` 这类行 -> 字典（dumpsys battery 的结构很稳定）。"""
    fields: dict[str, str] = {}
    for line in (text or "").splitlines():
        match = _BATTERY_LINE.match(line)
        if match is None:
            continue
        fields[match.group(1).strip().lower()] = match.group(2).strip()
    return fields


def _int_field(fields: Mapping[str, str], key: str) -> int | None:
    value = fields.get(key)
    if value is None:
        return None
    digits = _DIGITS.search(value)
    return int(digits.group(0)) if digits else None


def parse_battery(text: str, *, capacity_mah: float | None = None) -> BatteryInfo:
    """dumpsys battery -> BatteryInfo；状态码翻成中文，未知码保留原值。"""
    fields = parse_battery_fields(text)
    if not fields:
        return BatteryInfo(capacity_mah=capacity_mah)

    def label(mapping: Mapping[int, str], key: str) -> str | None:
        code = _int_field(fields, key)
        if code is None:
            return None
        return mapping.get(code, str(code))

    temperature = _int_field(fields, "temperature")
    plugged = label(BATTERY_PLUGGED, "plugged")
    if plugged is None:
        # Android 12+ 只输出 `USB powered: true` 这类布尔行，没有 `plugged: 2`
        for key, text in (
            ("usb powered", "USB"),
            ("ac powered", "交流电"),
            ("wireless powered", "无线"),
            ("dock powered", "底座"),
        ):
            if fields.get(key, "").lower() == "true":
                plugged = text
                break
    return BatteryInfo(
        status=label(BATTERY_STATUS, "status"),
        health=label(BATTERY_HEALTH, "health"),
        plugged=plugged,
        level=_int_field(fields, "level"),
        scale=_int_field(fields, "scale"),
        voltage_mv=_int_field(fields, "voltage"),
        temperature_c=None if temperature is None else temperature / 10.0,
        technology=fields.get("technology") or None,
        capacity_mah=capacity_mah,
    )


def parse_capacity_mah(text: str) -> float | None:
    """charge_full_design：多数机型单位 µAh（5000000），少数直接给 mAh。"""
    digits = _DIGITS.search(text or "")
    if digits is None:
        return None
    value = float(digits.group(0))
    if value <= 0:
        return None
    mah = value / 1000.0 if value >= 20000 else value
    if not 500.0 <= mah <= 20000.0:
        return None
    return round(mah, 0)


# ---------------------------------------------------------------------------
# 解析：内存 / 存储 / 屏幕 / 系统
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MemoryInfo:
    total_kb: int | None = None
    available_kb: int | None = None

    @property
    def used_kb(self) -> int | None:
        if self.total_kb is None or self.available_kb is None:
            return None
        return max(0, self.total_kb - self.available_kb)


def parse_meminfo(text: str) -> MemoryInfo:
    values: dict[str, int] = {}
    for line in (text or "").splitlines():
        match = _MEM_LINE.match(line.strip())
        if match is None:
            continue
        values[match.group(1).lower()] = int(match.group(2))
    available = values.get("memavailable")
    if available is None:
        available = values.get("memfree")
    return MemoryInfo(total_kb=values.get("memtotal"), available_kb=available)


@dataclass(frozen=True)
class StorageInfo:
    total_kb: int | None = None
    used_kb: int | None = None
    available_kb: int | None = None


def parse_df(text: str) -> StorageInfo:
    """`df -k /data` -> 容量；优先取挂载点为 /data 的那一行。"""
    fallback: StorageInfo | None = None
    for line in (text or "").splitlines():
        match = _DF_LINE.search(line)
        if match is None:
            continue
        total, used, available, mount = match.groups()
        info = StorageInfo(int(total), int(used), int(available))
        if mount == "/data":
            return info
        if fallback is None:
            fallback = info
    return fallback or StorageInfo()


@dataclass(frozen=True)
class DisplayInfo:
    width: int | None = None
    height: int | None = None
    density: int | None = None
    refresh_hz: float | None = None

    @property
    def resolution_text(self) -> str | None:
        if self.width is None or self.height is None:
            return None
        return f"{self.width} X {self.height} pixels"

    @property
    def density_text(self) -> str | None:
        return None if self.density is None else f"{self.density} dpi"

    @property
    def refresh_text(self) -> str | None:
        return None if self.refresh_hz is None else f"{self.refresh_hz:g} Hz"

    @property
    def inches_text(self) -> str | None:
        """对角线像素 / dpi = 屏幕尺寸（英寸），与系统设置口径一致。"""
        if self.width is None or self.height is None or not self.density:
            return None
        diagonal = math.hypot(self.width, self.height) / float(self.density)
        return f"{diagonal:.2f} inches"


def parse_wm_size(text: str) -> tuple[int | None, int | None]:
    match = _WM_SIZE.search(text or "")
    if match is None:
        return None, None
    return int(match.group(1)), int(match.group(2))


def parse_wm_density(text: str) -> int | None:
    match = _WM_DENSITY.search(text or "")
    return int(match.group(1)) if match else None


def parse_refresh_hz(text: str) -> float | None:
    for pattern in _REFRESH:
        match = pattern.search(text or "")
        if match is None:
            continue
        value = float(match.group(1))
        if 1.0 <= value <= 480.0:
            return value
    return None


def parse_system_shell(text: str) -> tuple[str | None, str | None]:
    """`wm size; wm density; echo __ARCH__; uname -m; echo __KERNEL__; uname -r`。"""
    arch: str | None = None
    kernel: str | None = None
    section = ""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped == "__ARCH__":
            section = "arch"
            continue
        if stripped == "__KERNEL__":
            section = "kernel"
            continue
        if not stripped:
            continue
        if section == "arch" and arch is None:
            arch = stripped
        elif section == "kernel" and kernel is None:
            kernel = stripped
    return arch, kernel


_ABI_ARCH = {
    "arm64-v8a": "aarch64",
    "armeabi-v7a": "arm",
    "armeabi": "arm",
    "x86_64": "x86_64",
    "x86": "x86",
}


def abi_arch(abi: str | None) -> str | None:
    if not abi:
        return None
    first = str(abi).split(",")[0].strip()
    return _ABI_ARCH.get(first, first or None)



# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DeviceDetails:
    """设备信息页的三组键值（中文键，值已格式化）。"""

    serial: str
    captured_at: str
    hardware: dict[str, str] = field(default_factory=dict)
    battery: dict[str, str] = field(default_factory=dict)
    system: dict[str, str] = field(default_factory=dict)

    @property
    def sections(self) -> tuple[tuple[str, dict[str, str]], ...]:
        return (("硬件", self.hardware), ("电池", self.battery), ("系统", self.system))

    def value(self, section: str, key: str, default: str = "—") -> str:
        for name, rows in self.sections:
            if name == section:
                return rows.get(key, default)
        return default


def _prop(props: Mapping[str, str], *keys: str) -> str | None:
    for key in keys:
        value = (props.get(key) or "").strip()
        if value and value.lower() not in {"unknown", "null"}:
            return value
    return None


def _put(rows: dict[str, str], key: str, value: str | None) -> None:
    if value:
        rows[key] = value


def _gb_text(used_kb: int | None, total_kb: int | None) -> str | None:
    if total_kb is None:
        return None
    total = total_kb / 1024.0 / 1024.0
    used = (used_kb or 0) / 1024.0 / 1024.0
    return f"{used:.2f}/{total:.2f} GB"


def build_details(
    serial: str,
    props: Mapping[str, str],
    *,
    battery_text: str = "",
    meminfo_text: str = "",
    df_text: str = "",
    system_text: str = "",
    display_text: str = "",
    capacity_text: str = "",
    captured_at: datetime | None = None,
) -> DeviceDetails:
    """把原始报文拼成设备信息页的三组键值（缺字段就不写，界面显示「—」）。"""
    stamp = (captured_at or datetime.now()).strftime(TIME_FORMAT)
    hardware: dict[str, str] = {}
    battery: dict[str, str] = {}
    system: dict[str, str] = {}

    abi = _prop(props, "ro.product.cpu.abilist", "ro.product.cpu.abi")
    product = _prop(props, "ro.product.name")
    device = _prop(props, "ro.product.device")
    if product and device and product != device:
        product_device = f"{product} / {device}"
    else:
        product_device = product or device

    _put(hardware, "品牌", _prop(props, "ro.product.brand", "ro.product.manufacturer"))
    _put(hardware, "型号", _prop(props, "ro.product.model"))
    _put(hardware, "硬件", _prop(props, "ro.hardware", "ro.board.platform"))
    _put(hardware, "支持的 ABI", abi)
    _put(hardware, "ID", _prop(props, "ro.build.id"))
    _put(hardware, "DISPLAY", _prop(props, "ro.build.display.id"))
    _put(hardware, "BOARD", _prop(props, "ro.product.board"))
    _put(hardware, "产品 / 设备", product_device)
    baseband = _prop(props, "gsm.version.baseband")
    if baseband:
        baseband = baseband.split(",")[0].strip()
    _put(hardware, "基带", baseband)
    _put(hardware, "序列", _prop(props, "ro.serialno", "ro.boot.serialno"))

    width, height = parse_wm_size(system_text)
    display = DisplayInfo(
        width=width,
        height=height,
        density=parse_wm_density(system_text),
        refresh_hz=parse_refresh_hz(display_text),
    )
    _put(hardware, "屏幕尺寸", display.inches_text)
    _put(hardware, "屏幕分辨率", display.resolution_text)
    _put(hardware, "屏幕像素密度", display.density_text)
    _put(hardware, "屏幕最高帧率", display.refresh_text)

    memory = parse_meminfo(meminfo_text)
    _put(hardware, "内存 已用/全部", _gb_text(memory.used_kb, memory.total_kb))
    storage = parse_df(df_text)
    _put(hardware, "存储 已用/全部", _gb_text(storage.used_kb, storage.total_kb))

    battery_info = parse_battery(battery_text, capacity_mah=parse_capacity_mah(capacity_text))
    _put(battery, "状态", battery_info.status)
    _put(battery, "类型", battery_info.technology)
    _put(battery, "健康", battery_info.health)
    _put(battery, "电源", battery_info.plugged)
    _put(battery, "百分比", battery_info.percent_text)
    _put(battery, "电压", battery_info.voltage_text)
    _put(battery, "温度", battery_info.temperature_text)
    _put(battery, "电池容量", battery_info.capacity_text)

    release = _prop(props, "ro.build.version.release", "ro.build.version.release_or_codename")
    codename = _prop(props, "ro.build.version.codename")
    if codename is None or codename == "REL" or codename == release:
        codename = _prop(props, "ro.build.version.release_or_codename")
    if codename in {release, "REL"}:
        codename = None
    java_name = _prop(props, "java.vm.name")
    java_version = _prop(props, "java.vm.version")
    java_vm = " ".join(part for part in (java_name, java_version) if part) or None
    arch, kernel = parse_system_shell(system_text)
    _put(system, "SDK_INT", _prop(props, "ro.build.version.sdk"))
    _put(system, "RELEASE", release)
    _put(system, "VERSION NAME", codename)
    _put(system, "BOOTLOADER", _prop(props, "ro.bootloader"))
    _put(system, "JAVA VM", java_vm)
    _put(system, "OS ARCHITECTURE", arch or abi_arch(abi))
    _put(system, "OS VERSION", kernel)
    _put(system, "安全补丁", _prop(props, "ro.build.version.security_patch"))

    return DeviceDetails(
        serial=str(serial),
        captured_at=stamp,
        hardware=hardware,
        battery=battery,
        system=system,
    )


# ---------------------------------------------------------------------------
# adb 采集
# ---------------------------------------------------------------------------
class DeviceDetailsInspector:
    """一次采集设备硬件 / 电池 / 系统信息（只读命令，失败字段留空）。"""

    def __init__(self, client: AdbClient) -> None:
        self.client = client

    def _shell(self, command: str, *, timeout_s: float = SHELL_TIMEOUT_S) -> str:
        try:
            result = self.client.shell(command, timeout_s=timeout_s, retry=0)
        except CollectorError:
            return ""
        return result.out if result.ok else ""

    def collect(self, serial: str) -> DeviceDetails:
        """getprop 拿不到（设备掉线）会抛异常，其余命令失败只让对应字段留空。"""
        props = DeviceInspector(self.client).fetch_props()
        return build_details(
            serial,
            props,
            battery_text=self._shell("dumpsys battery"),
            meminfo_text=self._shell("cat /proc/meminfo"),
            df_text=self._shell("df -k /data"),
            system_text=self._shell(SYSTEM_SHELL),
            display_text=self._shell(REFRESH_SHELL),
            capacity_text=self._shell(CAPACITY_SHELL),
        )
