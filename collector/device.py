"""设备发现与无线连接（USB 一次 -> adb tcpip -> WiFi 采集）。

现场流程：
    pair()    USB 连着时执行：adb tcpip 5555 -> 读取 wlan0 地址 -> adb connect，返回 10.x.x.x:5555
    resolve() 拔掉 USB 后重新定位设备：序列号直连 > mDNS 广播 > wlan0 上次地址
随机化 MAC 的机型（Android 10+ 默认开启）无法用 ARP 的 MAC 反查 IP，所以只认 mDNS 与设备自报地址。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from collector.adb_client import AdbClient
from collector.errors import DeviceNotFoundError


@dataclass(frozen=True)
class DeviceEntry:
    """adb devices -l 的一行。"""

    serial: str
    state: str
    product: str | None = None
    model: str | None = None
    device: str | None = None
    transport_id: str | None = None
    extra: tuple[str, ...] = ()

    @property
    def is_wireless(self) -> bool:
        return ":" in self.serial and not self.serial.startswith("emulator")

    def describe(self) -> str:
        state_label = {
            "device": "在线",
            "unauthorized": "未授权",
            "offline": "离线",
        }.get(self.state, self.state)
        model = self.model or self.product or "未知机型"
        link = "WiFi" if self.is_wireless else "USB"
        return f"{self.serial}  {state_label}  {model}  [{link}]"


def parse_devices(text: str) -> list[DeviceEntry]:
    """解析 `adb devices -l` 输出。"""
    entries: list[DeviceEntry] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        fields: dict[str, str] = {}
        extra: list[str] = []
        for token in parts[2:]:
            key, _, value = token.partition(":")
            if value:
                fields[key] = value
            else:
                extra.append(token)
        entries.append(
            DeviceEntry(
                serial=serial,
                state=state,
                product=fields.get("product"),
                model=fields.get("model"),
                device=fields.get("device"),
                transport_id=fields.get("transport_id"),
                extra=tuple(extra),
            )
        )
    return entries


def list_devices(client: AdbClient) -> list[DeviceEntry]:
    return parse_devices(client.devices())


@dataclass(frozen=True)
class DeviceInfo:
    """采集时写进工程/日志的设备档案。

    English: ``sim_operator_numeric`` is the SIM/registration PLMN. Keep it
    separate from display text so ``operator_display_name`` can resolve
    46015/46020 even when the vendor omits an alpha name.
    """

    serial: str
    manufacturer: str = ""
    brand: str = ""
    model: str = ""
    product: str = ""
    android_release: str = ""
    sdk: int = 0
    abi: str = ""
    baseband: str = ""
    wireless: bool = False
    sim_operator_numeric: str = ""
    sim_operator_alpha: str = ""
    operator_alpha: str = ""
    network_type: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "manufacturer": self.manufacturer,
            "brand": self.brand,
            "model": self.model,
            "product": self.product,
            "android_release": self.android_release,
            "sdk": self.sdk,
            "abi": self.abi,
            "baseband": self.baseband,
            "wireless": self.wireless,
            "sim_operator_numeric": self.sim_operator_numeric,
            "sim_operator_alpha": self.sim_operator_alpha,
            "operator_alpha": self.operator_alpha,
            "network_type": self.network_type,
        }

    @property
    def label(self) -> str:
        return f"{self.manufacturer} {self.model}".strip() or self.serial


def _to_int(value: str) -> int:
    try:
        return int(str(value).split(".")[0].strip())
    except (TypeError, ValueError):
        return 0


class DeviceInspector:
    """一次 getprop 拿全设备档案（额外口径见 parsers/props.py）。"""

    def __init__(self, client: AdbClient) -> None:
        self.client = client

    def fetch_props(self) -> dict[str, str]:
        from collector.parsers.props import parse_getprop

        result = self.client.run(["shell", "getprop"], timeout_s=self.client.command_timeout_s)
        if not result.ok:
            raise DeviceNotFoundError(f"读取设备属性失败：{result.first_error_line or result.err}")
        return parse_getprop(result.out)

    def info(self, serial: str | None = None) -> DeviceInfo:
        from collector.parsers.props import first_slot

        props = self.fetch_props()
        target = serial or self.client.serial or ""
        # English: prefer the SIM operator; fall back to the currently
        # registered network operator for dual-SIM/roaming devices.
        sim_numeric = (
            first_slot(props.get("gsm.sim.operator.numeric", ""))
            or first_slot(props.get("gsm.operator.numeric", ""))
            or ""
        )
        sim_alpha = (
            first_slot(props.get("gsm.sim.operator.alpha", ""))
            or first_slot(props.get("gsm.operator.alpha", ""))
            or ""
        )
        return DeviceInfo(
            serial=target,
            manufacturer=props.get("ro.product.manufacturer", ""),
            brand=props.get("ro.product.brand", ""),
            model=props.get("ro.product.model", ""),
            product=props.get("ro.product.name", ""),
            android_release=props.get("ro.build.version.release", ""),
            sdk=_to_int(props.get("ro.build.version.sdk", "")),
            abi=props.get("ro.product.cpu.abi", ""),
            baseband=first_slot(props.get("gsm.version.baseband", "")) or "",
            wireless=":" in target,
            sim_operator_numeric=sim_numeric,
            sim_operator_alpha=sim_alpha,
            operator_alpha=first_slot(props.get("gsm.operator.alpha", "")) or "",
            network_type=first_slot(props.get("gsm.network.type", "")) or "",
        )


@dataclass(frozen=True)
class WirelessEndpoint:
    """WiFi 下的 adb 端点（host:port 即 adb 序列号）。"""

    host: str
    port: int
    source: str = "unknown"
    name: str = ""

    @property
    def serial(self) -> str:
        return f"{self.host}:{self.port}"

    def describe(self) -> str:
        return f"{self.serial}（来源：{self.source}）"


class WirelessConnector:
    """把 USB 连接切成 WiFi 连接，并在之后重新定位设备。"""

    def __init__(self, client: AdbClient, port: int = 5555) -> None:
        self.client = client
        self.port = int(port)

    # ------------------------------------------------------------------
    # 地址探测
    # ------------------------------------------------------------------
    def wlan_ip(self) -> str | None:
        """从设备自报的 wlan* 地址取 IPv4。"""
        result = self.client.run(["shell", "ip -f inet addr"], timeout_s=10.0, retry=0)
        if not result.ok:
            return None
        current = ""
        for line in result.out.splitlines():
            stripped = line.strip()
            if stripped[:1].isdigit() and ": " in stripped:
                current = stripped.split(": ", 1)[1].split(":", 1)[0].strip()
                continue
            if current.startswith("wlan") and stripped.startswith("inet "):
                return stripped.split()[1].split("/")[0]
        return None

    def mdns_endpoints(self) -> list[WirelessEndpoint]:
        """解析 `adb mdns services`，只留可直连的 _adb._tcp 记录。"""
        result = self.client.with_serial(None).run(["mdns", "services"], timeout_s=10.0, retry=0)
        if not result.ok:
            return []
        endpoints: list[WirelessEndpoint] = []
        for line in result.out.splitlines():
            parts = line.split()
            if len(parts) < 3 or parts[1] != "_adb._tcp.":
                continue
            host, _, port = parts[2].rpartition(":")
            if not host or host in {"0.0.0.0", "[::]"} or not port.isdigit():
                continue
            endpoints.append(
                WirelessEndpoint(host=host, port=int(port), source="mdns", name=parts[0])
            )
        return endpoints

    def resolve(self, preferred_host: str | None = None) -> WirelessEndpoint | None:
        """按 序列号直连 > mDNS > 设备自报地址 > 上次地址 的顺序定位。"""
        serial = self.client.serial or ""
        if ":" in serial:
            host, _, port = serial.rpartition(":")
            if port.isdigit():
                return WirelessEndpoint(host, int(port), source="configured")
        for endpoint in self.mdns_endpoints():
            if endpoint.host == "127.0.0.1":
                continue
            return endpoint
        ip = self.wlan_ip()
        if ip:
            return WirelessEndpoint(ip, self.port, source="wlan0")
        if preferred_host:
            return WirelessEndpoint(preferred_host, self.port, source="last-known")
        return None

    # ------------------------------------------------------------------
    # 切换 / 连接
    # ------------------------------------------------------------------
    def connect(self, endpoint: WirelessEndpoint) -> str:
        """adbd 监听全局，connect 不能带 -s。"""
        result = self.client.with_serial(None).run(
            ["connect", endpoint.serial], timeout_s=self.client.command_timeout_s, retry=0
        )
        return (result.out or result.err).strip()

    def enable(self, *, wait_s: float = 1.5, attempts: int = 3) -> WirelessEndpoint:
        """USB 在线时执行：adb tcpip -> 读 wlan0 -> adb connect -> 验证。"""
        serial = self.client.require_device()
        if ":" in serial:
            raise DeviceNotFoundError("当前已是 WiFi 连接；adb tcpip 需要先用 USB 连一次手机")
        self.client.tcpip(self.port)
        time.sleep(wait_s)
        ip = self.wlan_ip()
        if not ip:
            raise DeviceNotFoundError("未读取到手机 WiFi 地址：请确认手机已连接 WiFi 后再执行配对")
        endpoint = WirelessEndpoint(ip, self.port, source="tcpip")
        last_message = ""
        for _ in range(max(1, attempts)):
            last_message = self.connect(endpoint)
            if self.client.with_serial(endpoint.serial).has_device():
                return endpoint
            time.sleep(1.0)
        raise DeviceNotFoundError(f"无线连接失败：{last_message or 'adb connect 无响应'}")
