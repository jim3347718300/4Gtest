"""设备连接服务：设备管理页与顶部状态栏的唯一数据入口。

职责：
    * 列出 adb 设备（型号 / 安卓版本 / 运营商 / 网络状态 / 信号）；
    * 取主卡实时指标（复用 dumpsys telephony.registry 解析，口径与采集器一致）；
    * USB <-> WiFi 切换（adb tcpip + wlan0 地址 + adb connect）；
    * 断开无线连接 / 判断设备是否仍然在线。

界面层只调用这里，不直接拼 adb 命令；adb 调用全部在后台线程里执行。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from collector.adb_client import AdbClient
from collector.apk_probe import (
    GNSS_MIN_VERSION,
    PHOTO_MIN_VERSION,
    ApkProbe,
    ApkStatus,
    find_local_apk,
)
from collector.config import CollectorConfig
from collector.device import (
    DeviceEntry,
    DeviceInspector,
    WirelessConnector,
    WirelessEndpoint,
    list_devices,
)
from collector.device_details import DeviceDetails, DeviceDetailsInspector
from collector.errors import AdbCommandError, CollectorError
from collector.merge import SampleMetrics, extract_metrics
from collector.parsers.cellinfo_json import CellDump
from collector.parsers.earfcn import band_from_earfcn
from collector.parsers.props import NETWORK_TYPE_LABELS
from collector.parsers.registry import parse_registry
from collector.parsers.text_utils import operator_from_plmn
from db.models import TIME_FORMAT, operator_display_name

_ENDPOINT_RE = re.compile(r"^(?P<host>[A-Za-z0-9_.\-]+):(?P<port>\d{2,5})$")

# RSRP 分档：(下限, 文字, 等级 0~4)，等级供界面着色
_RSRP_LEVELS = ((-85.0, "优", 4), (-95.0, "良", 3), (-105.0, "中", 2), (-115.0, "弱", 1))


def rsrp_quality(value: float | None) -> tuple[str, int]:
    """RSRP -> (中文等级, 0~4)，界面用来给顶部状态栏着色。"""
    if value is None:
        return "无信号", 0
    for threshold, text, level in _RSRP_LEVELS:
        if float(value) >= threshold:
            return text, level
    return "极弱", 0


def is_wireless_serial(serial: str) -> bool:
    return ":" in str(serial) and not str(serial).startswith("emulator")


def _version_text(status: ApkStatus) -> str:
    return f"v{status.version}" if status.version else "版本未知"


@dataclass(frozen=True)
class NeighborSnapshot:
    """一次实时快照里的邻区测量（按 RSRP 排序由服务层完成）。"""

    pci: int | None = None
    earfcn: int | None = None
    band: str | None = None
    rsrp: float | None = None
    rsrq: float | None = None


@dataclass(frozen=True)
class SignalSnapshot:
    """一次实时信号快照（顶部状态栏与设备详情共用）。"""

    captured_at: str
    in_service: bool | None = None
    network_type: str = ""
    rat: str = ""
    operator_code: str | None = None
    operator_alpha: str = ""
    plmn: str | None = None
    rsrp: float | None = None
    rsrq: float | None = None
    sinr: float | None = None
    rssi: float | None = None
    level: int | None = None
    pci: int | None = None
    ci: int | None = None
    tac: int | None = None
    earfcn: int | None = None
    band: str | None = None
    bandwidth: float | None = None
    ta: int | None = None
    phone_id: int | None = None
    neighbor_count: int = 0
    call_state: int | None = None
    neighbors: tuple[NeighborSnapshot, ...] = ()

    @property
    def operator_label(self) -> str:
        return operator_display_name(
            self.operator_code,
            self.operator_alpha,
            self.plmn,
            "未知运营商",
        )

    @property
    def quality(self) -> tuple[str, int]:
        return rsrp_quality(self.rsrp)

    @property
    def valid(self) -> bool:
        return self.rsrp is not None or self.rssi is not None

    def as_metrics_text(self) -> str:
        def fmt(value: float | None, unit: str = "") -> str:
            return "—" if value is None else f"{value:g}{unit}"

        return (
            f"RSRP {fmt(self.rsrp, ' dBm')} / RSRQ {fmt(self.rsrq, ' dB')} / "
            f"SINR {fmt(self.sinr, ' dB')} / 电平 {fmt(self.level)}"
        )


@dataclass(frozen=True)
class DeviceProfile:
    """设备列表的一行 + 详情面板数据。

    English: ``operator`` is already a display string; ``operator_code`` and
    ``operator_plmn`` stay raw for filtering/export. Do not collapse them.
    """

    serial: str
    state: str
    model: str = ""
    manufacturer: str = ""
    android: str = ""
    sdk: int = 0
    operator: str = ""
    operator_code: str | None = None
    network_type: str = ""
    signal: SignalSnapshot | None = None
    wireless: bool = False
    error: str = ""
    operator_plmn: str | None = None
    operator_alpha: str = ""

    @property
    def online(self) -> bool:
        return self.state == "device"

    @property
    def state_label(self) -> str:
        return {
            "device": "在线",
            "unauthorized": "未授权",
            "offline": "离线",
            "connecting": "连接中",
        }.get(self.state, self.state or "未知")

    @property
    def link_label(self) -> str:
        return "WiFi" if self.wireless else "USB"

    @property
    def label(self) -> str:
        name = f"{self.manufacturer} {self.model}".strip()
        return name or self.model or self.serial

    @property
    def android_text(self) -> str:
        if not self.android:
            return "—"
        return f"Android {self.android}（API {self.sdk}）" if self.sdk else f"Android {self.android}"

    @property
    def rsrp_text(self) -> str:
        if self.signal is None or self.signal.rsrp is None:
            return "—"
        text, _ = self.signal.quality
        return f"{self.signal.rsrp:g} dBm（{text}）"

    @property
    def network_text(self) -> str:
        parts = [part for part in (self.network_type, self.operator) if part]
        return " / ".join(parts) if parts else "—"


@dataclass(frozen=True)
class ApkSetupResult:
    """一次「初始化手机」的结果（自动安装与手动按钮共用）。"""

    serial: str
    status: ApkStatus
    action: str = "checked"
    apk_path: Path | None = None
    message: str = ""

    @property
    def ready(self) -> bool:
        return self.status.ready

    @property
    def installed(self) -> bool:
        return self.status.installed

    @property
    def version_text(self) -> str:
        return _version_text(self.status)


class DeviceService:
    """封装 adb：设备发现、实时信号、无线连接、辅助 APK 初始化。"""

    def __init__(
        self,
        client: AdbClient,
        *,
        local_apk_dir: str | Path | None = None,
        apk_path: str | Path | None = None,
        use_apk: bool = True,
    ) -> None:
        self.client = client
        self.local_apk_dir = Path(local_apk_dir) if local_apk_dir is not None else None
        self.apk_path = Path(apk_path) if apk_path is not None else None
        self.use_apk = bool(use_apk)

    @classmethod
    def from_config(
        cls, config: CollectorConfig | None = None, *, adb_path: str | Path | None = None
    ) -> "DeviceService":
        """按配置定位 adb 并构造服务（找不到 adb 时抛 AdbNotFoundError）。"""
        base = config or CollectorConfig.from_env()
        if adb_path is not None:
            base = base.with_overrides(adb_path=Path(adb_path))
        return cls(
            AdbClient.from_config(base),
            local_apk_dir=base.local_apk_dir,
            use_apk=base.use_apk,
        )

    # ------------------------------------------------------------------
    # 辅助 APK
    # ------------------------------------------------------------------
    def local_apk_path(self) -> Path | None:
        """返回本机待安装 APK；显式指定优先，否则取 apk/ 目录下最新的 .apk。"""
        if self.apk_path is not None:
            return self.apk_path
        if self.local_apk_dir is not None:
            return find_local_apk(self.local_apk_dir)
        return find_local_apk()

    @property
    def apk_available(self) -> bool:
        path = self.local_apk_path()
        return path is not None and path.is_file()

    def apk_probe(self, serial: str) -> ApkProbe:
        target = str(serial or "").strip()
        if not target:
            raise ValueError("请先选择一台设备")
        return ApkProbe(
            self.client.with_serial(target),
            timeout_s=max(10.0, self.client.shell_timeout_s),
        )

    def apk_status(self, serial: str, *, refresh: bool = True) -> ApkStatus:
        return self.apk_probe(serial).status(refresh=refresh)

    def initialize_apk(
        self,
        serial: str,
        *,
        apk_path: str | Path | None = None,
        force: bool = False,
    ) -> ApkSetupResult:
        """确保手机端 APK 已安装且权限就绪。

        * 已就绪：直接返回，不重复安装（自动扫描每 3 秒一次也安全）；
        * 已安装但缺权限：先 `pm grant` 补齐，不重装；
        * 未安装 / force=True：安装 `apk/` 下最新 APK（`-r -g`），再复查权限；
        * 定位开关关闭不算安装失败，返回状态并提示用户打开定位。
        """
        target = str(serial or "").strip()
        if not target:
            raise ValueError("请先选择一台设备")
        if not self.use_apk:
            raise CollectorError("辅助 APK 已被配置关闭（FG_USE_APK=0）")

        probe = self.apk_probe(target)
        status = probe.status(refresh=True)
        if status.ready and not force:
            message = f"辅助 APK 已就绪（{_version_text(status)}），无需重复安装"
            if not status.supports_gnss:
                message += (
                    f"；但 v{status.version or '?'} 只上报小区、不采集 GPS 坐标，"
                    f"请升级到 {GNSS_MIN_VERSION}+"
                )
            elif not status.supports_photo:
                message += f"；四周照片功能需升级到 {PHOTO_MIN_VERSION}+"
            return ApkSetupResult(
                serial=target,
                status=status,
                action="ready",
                message=message,
            )

        if status.installed and not force:
            action = "checked"
            if status.missing_permissions:
                probe.grant()
                status = probe.status(refresh=True)
                action = "granted"
            if status.ready:
                message = f"辅助 APK 已就绪（{_version_text(status)}），权限已补齐"
            else:
                message = f"辅助 APK 已安装但尚未就绪：{status.reason or '未知原因'}"
            return ApkSetupResult(serial=target, status=status, action=action, message=message)

        source = Path(apk_path) if apk_path is not None else self.local_apk_path()
        if source is None:
            base = self.local_apk_dir or "apk/"
            raise CollectorError(
                f"未找到手机端 APK：请先执行 apk\\gradlew.bat assembleDebug，"
                f"或把 APK 放到 {base} 后重试"
            )
        if not source.is_file():
            raise CollectorError(f"APK 文件不存在：{source}")

        probe.install(source)
        status = probe.status(refresh=True)
        if not status.installed:
            raise CollectorError(f"APK 安装命令已返回，但手机仍看不到应用：{status.reason or '未知原因'}")
        if status.ready:
            message = f"已安装手机端 APK（{_version_text(status)}）并完成授权"
        else:
            message = f"已安装手机端 APK，但尚未就绪：{status.reason or '未知原因'}"
        return ApkSetupResult(
            serial=target,
            status=status,
            action="installed",
            apk_path=source,
            message=message,
        )

    # ------------------------------------------------------------------
    # 设备列表
    # ------------------------------------------------------------------
    def list_entries(self) -> list[DeviceEntry]:
        return list_devices(self.client)

    def scan(self, *, with_signal: bool = True) -> list[DeviceProfile]:
        """列出所有设备并补齐档案/信号；单台设备失败只写进 error，不影响列表。"""
        return [self._profile(entry, with_signal) for entry in self.list_entries()]

    def profile(self, serial: str, *, with_signal: bool = True) -> DeviceProfile | None:
        serial = str(serial or "").strip()
        if not serial:
            return None
        for entry in self.list_entries():
            if entry.serial == serial:
                return self._profile(entry, with_signal)
        return None

    def metrics(self, serial: str, *, cell_dump: CellDump | None = None) -> SampleMetrics | None:
        """读一次 dumpsys telephony.registry，返回含邻区列表的原始指标。

        传入 APK dump 时，用它的真实 PCI/CI/TAC/邻区覆盖 Android 13+ 打码字段
        （信号类字段仍以 registry 为准，取不到才用 APK 补）。
        """
        client = self.client.with_serial(serial)
        result = client.shell(
            "dumpsys telephony.registry", timeout_s=client.command_timeout_s, retry=0
        )
        if not result.ok:
            raise AdbCommandError(result.command, result.code, result.first_error_line or "读取信号失败")
        return extract_metrics(parse_registry(result.out), cell_dump=cell_dump)

    def cell_dump(self, serial: str, *, foreground: bool = False) -> tuple[CellDump | None, str]:
        """读一次辅助 APK 的小区信息（真实 PCI/CI/邻区）；失败返回 (None, 原因)。

        APK 只是增强通道：未安装 / 定位关闭时返回中文原因，调用方继续用 registry 口径。
        ``foreground=True`` 走 Activity 通道，用于取新定位/卫星（广播在后台只能拿缓存值）。
        """
        if not self.use_apk:
            return None, "辅助 APK 已关闭（FG_USE_APK=0），PCI/CI/邻区取不到"
        target = str(serial or "").strip()
        if not target:
            raise ValueError("请先选择一台设备")
        return self.apk_probe(target).read_dump(foreground=foreground)

    def live_running(self, serial: str) -> bool:
        """手机端持续定位服务是否在运行（只读；PC 不负责启停）。"""
        if not self.use_apk:
            return False
        target = str(serial or "").strip()
        if not target:
            return False
        try:
            return self.apk_probe(target).live_running()
        except Exception:  # noqa: BLE001 - 状态查询失败按未运行处理
            return False

    def signal(self, serial: str) -> SignalSnapshot | None:
        """读一次注册表并转换成界面快照（含邻区，按 RSRP 降序）。"""
        metrics = self.metrics(serial)
        if metrics is None:
            return None
        return self._to_signal(metrics)

    def details(self, serial: str) -> DeviceDetails:
        """读取硬件 / 电池 / 系统信息（设备页「设备信息」Tab 用）。"""
        target = str(serial or "").strip()
        if not target:
            raise ValueError("请先选择一台设备")
        return DeviceDetailsInspector(self.client.with_serial(target)).collect(target)

    # ------------------------------------------------------------------
    # USB <-> WiFi
    # ------------------------------------------------------------------
    def enable_wireless(self, serial: str, port: int = 5555, *, wait_s: float = 1.5) -> WirelessEndpoint:
        """USB 在线时切到 WiFi：adb tcpip -> 读 wlan0 -> adb connect。"""
        connector = WirelessConnector(self.client.with_serial(serial), port=port)
        return connector.enable(wait_s=wait_s)

    def connect_wireless(self, endpoint: str, *, timeout_s: float = 15.0) -> str:
        """连接一个已知的 WiFi 端点（host:port），返回 adb 原始提示。"""
        target = str(endpoint or "").strip()
        match = _ENDPOINT_RE.match(target)
        if match is None:
            raise ValueError(f"WiFi 地址格式应为 host:port（例如 192.168.1.20:5555）：{endpoint!r}")
        port = int(match.group("port"))
        if not 1 <= port <= 65535:
            raise ValueError(f"端口非法：{port}")
        result = self.client.with_serial(None).run(
            ["connect", target], timeout_s=timeout_s, retry=0, check=True
        )
        message = (result.out or result.err).strip()
        if "cannot" in message.lower() or "failed" in message.lower():
            raise CollectorError(f"WiFi 连接失败：{message}")
        return message or f"已发起连接：{target}"

    def disconnect(self, serial: str) -> str:
        """断开设备：WiFi 用 adb disconnect；USB 只能提示拔线（软件无法物理断开）。"""
        target = str(serial or "").strip()
        if not target:
            raise ValueError("请先选择一台设备")
        if not is_wireless_serial(target):
            return "USB 直连无法由软件断开：请拔掉数据线；如需无线测试，请先点「切换 WiFi」"
        result = self.client.with_serial(None).run(
            ["disconnect", target], timeout_s=self.client.command_timeout_s, retry=0
        )
        message = (result.out or result.err).strip()
        if not result.ok:
            raise AdbCommandError(result.command, result.code, message or "断开失败")
        return message or f"已断开：{target}"

    def is_online(self, serial: str) -> bool:
        try:
            entries = self.list_entries()
        except CollectorError:
            return False
        return any(entry.serial == serial and entry.state == "device" for entry in entries)


    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _profile(self, entry: DeviceEntry, with_signal: bool) -> DeviceProfile:
        wireless = entry.is_wireless
        if entry.state != "device":
            hint = (
                "手机未授权 USB 调试：请在手机上点「允许」，或重新插拔数据线"
                if entry.state == "unauthorized"
                else f"设备当前状态：{entry.state}"
            )
            return DeviceProfile(
                serial=entry.serial,
                state=entry.state,
                model=entry.model or "",
                wireless=wireless,
                error=hint,
            )
        client = self.client.with_serial(entry.serial)
        info = None
        error = ""
        try:
            info = DeviceInspector(client).info(entry.serial)
        except CollectorError as exc:
            error = str(exc)
        signal: SignalSnapshot | None = None
        if with_signal:
            try:
                signal = self.signal(entry.serial)
            except CollectorError as exc:
                error = error or str(exc)
        operator_plmn = (
            signal.plmn if signal and signal.plmn else None
        ) or (info.sim_operator_numeric if info and info.sim_operator_numeric else None)
        operator_code = signal.operator_code if signal and signal.operator_code else None
        if operator_code is None and operator_plmn:
            operator_code = operator_from_plmn(operator_plmn)
        operator_alpha = ""
        if signal is not None and signal.operator_alpha:
            operator_alpha = signal.operator_alpha
        elif info is not None:
            operator_alpha = info.sim_operator_alpha or info.operator_alpha or ""
        network_type = signal.network_type if signal else ""
        if not network_type and info is not None and info.network_type:
            network_type = NETWORK_TYPE_LABELS.get(info.network_type.upper(), info.network_type)
        return DeviceProfile(
            serial=entry.serial,
            state=entry.state,
            model=(info.model if info and info.model else entry.model) or "",
            manufacturer=info.manufacturer if info else "",
            android=info.android_release if info else "",
            sdk=info.sdk if info else 0,
            operator=operator_display_name(
                operator_code, operator_alpha, operator_plmn, ""
            ),
            operator_code=operator_code,
            network_type=network_type,
            signal=signal,
            wireless=wireless,
            error=error,
            operator_plmn=operator_plmn,
            operator_alpha=operator_alpha,
        )

    @staticmethod
    def _to_signal(metrics: SampleMetrics) -> SignalSnapshot:
        neighbor_items = tuple(
            NeighborSnapshot(
                pci=item.pci,
                earfcn=item.earfcn,
                band=band_from_earfcn(item.earfcn),
                rsrp=item.rsrp,
                rsrq=item.rsrq,
            )
            for item in sorted(
                metrics.neighbors,
                key=lambda value: (value.rsrp is None, -(value.rsrp or -999.0)),
            )
        )
        return SignalSnapshot(
            captured_at=metrics.captured_at.strftime(TIME_FORMAT),
            in_service=metrics.in_service,
            network_type="4G+" if metrics.network_mode == "LTE-A" else "4G",
            rat=metrics.network_mode,
            operator_code=metrics.operator,
            operator_alpha=metrics.operator_alpha,
            plmn=metrics.plmn,
            rsrp=metrics.rsrp,
            rsrq=metrics.rsrq,
            sinr=metrics.sinr,
            rssi=metrics.rssi,
            level=metrics.level,
            pci=metrics.pci,
            ci=metrics.ci,
            tac=metrics.tac,
            earfcn=metrics.earfcn,
            band=metrics.band,
            bandwidth=metrics.bandwidth,
            ta=metrics.ta,
            phone_id=metrics.phone_id,
            neighbor_count=len(neighbor_items),
            call_state=metrics.call_state,
            neighbors=neighbor_items,
        )
