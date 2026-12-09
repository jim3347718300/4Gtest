"""采集器测试夹具：真实设备报文 + 假 adb 进程。

fixtures/registry_vivo_v2309a.txt 是真机（vivo V2309A / Android 17）原始输出裁剪版：
保留 "last known state" 两个 Phone Id 段与少量 local logs，小区标识已被系统打码。
fixtures/registry_lte_open.txt 是构造的"未打码"报文（B3 / PCI 42），用于覆盖标识解析与邻区聚合。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from collector.apk_probe import APK_PACKAGE, REQUIRED_PERMISSIONS

FIXTURE_DIR = Path(__file__).resolve().with_name("fixtures")

_PACKAGE_TEXT = (
    f"Packages:\n  Package [{APK_PACKAGE}] (abc):\n"
    "    versionCode=1 minSdk=26 targetSdk=34\n"
    "    versionName=1.0.0\n"
    "    runtime permissions:\n"
    + "".join(f"      {name}: granted=true\n" for name in REQUIRED_PERMISSIONS)
)


def load_fixture(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


def fixture_path(name: str) -> Path:
    return FIXTURE_DIR / name


DEVICES_TEXT = (
    "List of devices attached\n"
    "10AE4Q0LL6006KX        device product:PD2309 model:V2309A device:PD2309 transport_id:7\n"
)

DEVICES_MULTI_TEXT = (
    "List of devices attached\n"
    "10AE4Q0LL6006KX        device product:PD2309 model:V2309A device:PD2309 transport_id:7\n"
    "10.141.243.139:5555    device product:PD2309 model:V2309A device:PD2309 transport_id:9\n"
)

DEVICES_UNAUTHORIZED_TEXT = (
    "List of devices attached\n"
    "10AE4Q0LL6006KX        unauthorized usb:1-1 transport_id:3\n"
)

MDNS_TEXT = (
    "List of discovered mdns services\n"
    "adb-10AE4Q0LL6006KX-Vru8bt\t_adb._tcp.\t10.141.243.139:5555\n"
    "adb-10AE4Q0LL6006KX-Vru8bt\t_adb-tls-connect._tcp.\t10.141.243.139:41645\n"
)

IP_ADDR_TEXT = (
    "1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 qdisc noqueue state UNKNOWN group default qlen 1000\n"
    "    inet 127.0.0.1/8 scope host lo\n"
    "36: wlan0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc uprio state UP group default qlen 3000\n"
    "    inet 10.141.243.139/24 brd 10.141.243.255 scope global dynamic wlan0\n"
)

# 设备信息页（硬件 / 电池 / 系统）用的真实报文裁剪版
BATTERY_TEXT = (
    "Current Battery Service state:\n"
    "  AC powered: false\n"
    "  USB powered: true\n"
    "  Wireless powered: false\n"
    "  Dock powered: false\n"
    "  status: 5\n"
    "  health: 2\n"
    "  present: true\n"
    "  level: 100\n"
    "  scale: 100\n"
    "  voltage: 4408\n"
    "  temperature: 341\n"
    "  technology: Li-poly\n"
)

MEMINFO_TEXT = (
    "MemTotal:       15690752 kB\n"
    "MemFree:         3312345 kB\n"
    "MemAvailable:    4096000 kB\n"
)

DF_TEXT = (
    "Filesystem        1K-blocks      Used Available Use% Mounted on\n"
    "/dev/block/dm-43 983531520 517734400 465797120  53% /data\n"
)

WM_TEXT = (
    "Physical size: 1260x2800\n"
    "Physical density: 452\n"
    "__ARCH__\n"
    "aarch64\n"
    "__KERNEL__\n"
    "6.1.172-android14-11-maybe-dirty\n"
)

DISPLAY_TEXT = "    mRefreshRate=120.0\n"
CAPACITY_TEXT = "5000000\n"


class FakeRunner:
    """替身 adb 进程：按子命令返回预置文本，并记录调用。"""

    def __init__(
        self,
        *,
        registry_text: str = "",
        props_text: str = "",
        devices_text: str = DEVICES_TEXT,
        mdns_text: str = MDNS_TEXT,
        ip_text: str = IP_ADDR_TEXT,
        registry_error: str = "",
        battery_text: str = BATTERY_TEXT,
        meminfo_text: str = MEMINFO_TEXT,
        df_text: str = DF_TEXT,
        system_text: str = WM_TEXT,
        display_text: str = DISPLAY_TEXT,
        capacity_text: str = CAPACITY_TEXT,
        timeout_times: int = 0,
        apk_installed: bool = False,
        apk_install_ok: bool = True,
        apk_install_error: str = "",
    ) -> None:
        self.registry_text = registry_text
        self.props_text = props_text
        self.devices_text = devices_text
        self.mdns_text = mdns_text
        self.ip_text = ip_text
        self.registry_error = registry_error
        self.battery_text = battery_text
        self.meminfo_text = meminfo_text
        self.df_text = df_text
        self.system_text = system_text
        self.display_text = display_text
        self.capacity_text = capacity_text
        self.timeout_times = timeout_times
        self.apk_installed = apk_installed
        self.apk_install_ok = apk_install_ok
        self.apk_install_error = apk_install_error
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], timeout: float) -> "subprocess.CompletedProcess[str]":
        self.calls.append(list(args))
        if "reconnect" not in args and self.timeout_times > 0:
            self.timeout_times -= 1
            raise subprocess.TimeoutExpired(args, timeout)
        joined = " ".join(args)
        if " devices" in joined:
            return subprocess.CompletedProcess(args, 0, self.devices_text, "")
        if " mdns services" in joined:
            return subprocess.CompletedProcess(args, 0, self.mdns_text, "")
        if joined.endswith(" shell ip -f inet addr"):
            return subprocess.CompletedProcess(args, 0, self.ip_text, "")
        if joined.endswith(" shell getprop"):
            return subprocess.CompletedProcess(args, 0, self.props_text, "")
        if joined.endswith(" shell dumpsys battery"):
            return subprocess.CompletedProcess(args, 0, self.battery_text, "")
        if joined.endswith(" shell cat /proc/meminfo"):
            return subprocess.CompletedProcess(args, 0, self.meminfo_text, "")
        if joined.endswith(" shell df -k /data"):
            return subprocess.CompletedProcess(args, 0, self.df_text, "")
        if " shell wm size; wm density; " in joined:
            return subprocess.CompletedProcess(args, 0, self.system_text, "")
        if "dumpsys display" in joined:
            return subprocess.CompletedProcess(args, 0, self.display_text, "")
        if joined.endswith(" shell cat /sys/class/power_supply/battery/charge_full_design"):
            return subprocess.CompletedProcess(args, 0, self.capacity_text, "")
        if joined.endswith(f" shell pm path {APK_PACKAGE}"):
            out = (
                f"package:/data/app/~~abc==/{APK_PACKAGE}-xyz==/base.apk\n"
                if self.apk_installed
                else ""
            )
            return subprocess.CompletedProcess(args, 0, out, "")
        if joined.endswith(f" shell dumpsys package {APK_PACKAGE}"):
            return subprocess.CompletedProcess(args, 0, _PACKAGE_TEXT, "")
        if joined.endswith(" shell settings get secure location_mode"):
            return subprocess.CompletedProcess(args, 0, "3\n", "")
        if " shell pm grant " in joined:
            return subprocess.CompletedProcess(args, 0, "", "")
        if " install -r -g " in f" {joined} ":
            if not self.apk_install_ok:
                return subprocess.CompletedProcess(
                    args,
                    1,
                    "",
                    self.apk_install_error or "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]",
                )
            self.apk_installed = True
            return subprocess.CompletedProcess(args, 0, "Performing Streamed Install\nSuccess\n", "")
        if joined.endswith(" shell dumpsys telephony.registry"):
            if self.registry_error:
                return subprocess.CompletedProcess(args, 1, "", self.registry_error)
            return subprocess.CompletedProcess(args, 0, self.registry_text, "")
        if joined.endswith(" version"):
            return subprocess.CompletedProcess(args, 0, "Android Debug Bridge version 1.0.41\n", "")
        if joined.endswith(" connect 10.141.243.139:5555"):
            return subprocess.CompletedProcess(args, 0, "connected to 10.141.243.139:5555", "")
        if joined.endswith(" tcpip 5555"):
            return subprocess.CompletedProcess(args, 0, "restarting in TCP mode port: 5555", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    @property
    def shell_commands(self) -> list[str]:
        return [call[-1] for call in self.calls if "shell" in call]
