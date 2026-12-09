"""实时监测服务：一次快照 = 服务小区核心参数 + 邻区排序 + 新增异常事件。

界面只调用 `MonitorService.sample()`；事件检测复用 collector.events 的状态机，
并可在指定工程下通过 SampleResultService.record_events() 统一写入 t_rf_event。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime

from collector.errors import CollectorError
from collector.events import EventConfig, EventDetector
from collector.merge import NeighborSample, SampleMetrics
from collector.parsers.cellinfo_json import CellDump, GnssFix
from collector.parsers.earfcn import band_duplex, band_from_earfcn, earfcn_to_dl_mhz
from db.database import DatabaseManager
from db.models import TIME_FORMAT, RfEvent, operator_display_name
from services.device_service import DeviceService
from services.sample_service import SampleResultService

STRONG_INTERFERER_RSRP = -95.0
STRONG_INTERFERER_SINR = 6.0
STRONG_INTERFERER_MARGIN = 3.0

# 辅助 APK 通道：成功结果复用 5 秒（registry 仍每次采样），失败 10 秒后重试
# （锁屏 / Doze 时 getAllCellInfo 会返回空，解锁后要尽快恢复成真值）
APK_REFRESH_S = 5.0
APK_ERROR_RETRY_S = 10.0
# APK 断源（锁屏、Doze、权限被回收）时，上一帧真实 PCI/CI/邻区最多沿用 5 分钟；
# 超过窗口就不再冒充实时值，只在界面上说明原因
APK_HOLD_S = 300.0
# 前台定位刷新：广播通道在 Android 10+ 属于后台，定位只能拿缓存值；
# 实时页每 20 秒用 Activity 通道取一次新坐标/卫星（Theme.NoDisplay，不闪屏）
GNSS_REFRESH_S = 20.0


@dataclass(frozen=True)
class LiveNeighbor:
    """实时邻区行（已按 RSRP 降序，strong_interference 供表格标红）。"""

    pci: int | None
    earfcn: int | None
    band: str | None
    rsrp: float | None
    rsrq: float | None
    rssi: float | None = None
    same_freq: bool = False
    strong_interference: bool = False

    @property
    def rsrp_text(self) -> str:
        return "—" if self.rsrp is None else f"{self.rsrp:g}"

    @property
    def rssi_text(self) -> str:
        return "—" if self.rssi is None else f"{self.rssi:g}"


@dataclass(frozen=True)
class LiveEvent:
    """用于界面提示的事件摘要（已解析 detail）。"""

    event_time: str
    event_type: str
    label: str
    message: str
    rsrp: float | None = None
    sinr: float | None = None

    def line(self) -> str:
        detail = self.message or self.label
        return f"{self.event_time[-8:]} [{self.label}] {detail}"


@dataclass(frozen=True)
class LiveSnapshot:
    """一次实时采样（除事件外不入库）。

    English: immutable cross-thread payload. The GUI may read it from the
    monitor callback, so every field must be plain data (no DAO/objects).
    """

    serial: str
    captured_at: str
    in_service: bool | None = None
    network_mode: str = "LTE"
    rsrp: float | None = None
    rsrq: float | None = None
    sinr: float | None = None
    rssi: float | None = None
    level: int | None = None
    pci: int | None = None
    ci: int | None = None
    enb_id: int | None = None
    tac: int | None = None
    earfcn: int | None = None
    band: str | None = None
    bandwidth: float | None = None
    ta: int | None = None
    mcc: int | None = None
    mnc: str | None = None
    plmn: str | None = None
    operator_code: str | None = None
    phone_id: int | None = None
    call_state: int | None = None
    identity_source: str = "registry"
    identity_note: str = ""
    apk_error: str = ""
    apk_captured_at: str = ""
    gnss: GnssFix | None = None
    neighbors: tuple[LiveNeighbor, ...] = ()
    masked_neighbors: int = 0
    events: tuple[LiveEvent, ...] = ()
    project_id: int | None = None
    point_id: int | None = None
    persist_error: str = ""
    operator_alpha: str = ""

    @property
    def call_label(self) -> str:
        return {0: "空闲", 1: "响铃", 2: "通话中"}.get(self.call_state, "—")

    @property
    def in_service_text(self) -> str:
        if self.in_service is None:
            return "未知"
        return "已驻网" if self.in_service else "脱网"

    @property
    def bandwidth_text(self) -> str:
        return "—" if self.bandwidth is None else f"{self.bandwidth:g} MHz"

    # ------------------------------------------------------------------
    # 运营商 / 小区标识（实时页的「网络运营商 / 服务小区」卡片）
    # ------------------------------------------------------------------
    @property
    def operator_label(self) -> str:
        return operator_display_name(
            self.operator_code,
            self.operator_alpha,
            self.plmn_text,
            "—",
        )

    @property
    def plmn_text(self) -> str:
        if self.plmn:
            return str(self.plmn)
        if self.mcc is not None and self.mnc:
            return f"{self.mcc}{self.mnc}"
        return "—"

    @property
    def mcc_text(self) -> str:
        return "—" if self.mcc is None else str(self.mcc)

    @property
    def mnc_text(self) -> str:
        return str(self.mnc) if self.mnc else "—"

    @property
    def eci_text(self) -> str:
        """ECI = eNB ID << 8 | Cell ID，括号里给出 (eNB-小区号) 便于核对。"""
        if self.ci is None:
            return "—"
        if self.enb_id is None:
            return str(self.ci)
        return f"{int(self.ci)}（{int(self.enb_id)}-{int(self.ci) & 0xFF}）"

    @property
    def freq_text(self) -> str:
        mhz = earfcn_to_dl_mhz(self.earfcn)
        return "—" if mhz is None else f"{mhz:g} MHz"

    @property
    def duplex(self) -> str | None:
        return band_duplex(self.band)

    @property
    def band_text(self) -> str:
        if not self.band:
            return "—"
        return f"{self.band} {self.duplex}" if self.duplex else str(self.band)

    @property
    def cell_type_text(self) -> str:
        mode = self.network_mode or "LTE"
        return f"{mode} {self.duplex}" if self.duplex else mode

    def value_of(self, name: str) -> float | None:
        """按字段名取曲线数值（None 保持 None，控件负责断线）。"""
        value = getattr(self, name, None)
        if value is None or isinstance(value, bool):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def metric_text(self, name: str) -> str:
        value = getattr(self, name, None)
        if value is None:
            return "—"
        if isinstance(value, float):
            return f"{value:g}"
        return str(value)

    @property
    def identity_source_text(self) -> str:
        """PCI/CI/邻区实际取自哪条通道（apk_cached = APK 断源时沿用上一帧）。"""
        if self.identity_source == "apk":
            return "辅助 APK"
        if self.identity_source == "apk_cached":
            return "辅助 APK（缓存）"
        return "registry"

    # ------------------------------------------------------------------
    # GNSS 定位 / 卫星（实时页「卫星定位」卡片）
    # ------------------------------------------------------------------
    @property
    def gnss_fix(self) -> bool:
        return self.gnss is not None and self.gnss.has_fix

    @property
    def gnss_coordinate_text(self) -> str:
        return "—" if self.gnss is None else self.gnss.coordinate_text

    @property
    def gnss_altitude_text(self) -> str:
        return "—" if self.gnss is None else self.gnss.altitude_text

    @property
    def gnss_accuracy_text(self) -> str:
        return "—" if self.gnss is None else self.gnss.accuracy_text

    @property
    def gnss_satellite_text(self) -> str:
        return "—" if self.gnss is None else self.gnss.satellite_text

    @property
    def gnss_cn0_text(self) -> str:
        return "—" if self.gnss is None else self.gnss.cn0_text

    @property
    def gnss_age_text(self) -> str:
        return "—" if self.gnss is None else self.gnss.age_text

    @property
    def gnss_provider_text(self) -> str:
        if self.gnss is None or not self.gnss.provider:
            return "—"
        return str(self.gnss.provider)

    @property
    def gnss_source(self) -> str:
        return "" if self.gnss is None else str(self.gnss.source or "")

    @property
    def gnss_source_text(self) -> str:
        """定位来自哪条通道：手机前台服务 / APK 一次性请求 / 缓存位置。"""
        return {
            "service": "手机持续定位",
            "activity": "前台一次",
            "last_known": "缓存位置",
            "apk": "辅助 APK",
        }.get(self.gnss_source, self.gnss_source)

    @property
    def gnss_status_text(self) -> str:
        """卡片底部一行摘要；定位不可用时说明原因，不冒充 0 坐标。"""
        if self.gnss is None:
            reason = self.apk_error or "辅助 APK 未上报定位"
            return f"未采集：{reason}"
        summary = self.gnss.summary()
        if self.gnss.source == "service":
            return f"{summary} · 持续定位"
        return summary

    def constellation_summary(self) -> str:
        """各星座卫星数，例如 «GPS 8 · 北斗 6 · GLONASS 4»。"""
        if self.gnss is None:
            return "—"
        counts = self.gnss.constellation_counts()
        if not counts:
            return "—"
        return " · ".join(f"{label} {count}" for _code, label, count in counts)


@dataclass
class _CachedDump:
    """辅助 APK 最近一次 dump（成功复用 5 秒，失败 10 秒内不重试）。"""

    serial: str
    at: float
    dump: CellDump | None
    error: str
    captured_at: str

    def fresh(self, serial: str, now: float, ttl_s: float) -> bool:
        if self.serial != serial:
            return False
        limit = ttl_s if self.dump is not None else max(ttl_s, APK_ERROR_RETRY_S)
        return now - self.at < limit


@dataclass(frozen=True)
class _StickyIdentity:
    """上一帧辅助 APK 读到的真实小区标识与邻区（断源期间回填用）。"""

    serial: str
    at: float
    captured_at: str
    pci: int | None
    ci: int | None
    enb_id: int | None
    tac: int | None
    earfcn: int | None
    band: str | None
    neighbors: tuple[NeighborSample, ...] = ()


class MonitorService:
    """实时采样 + 邻区排序 + 异常事件检测/入库。"""

    def __init__(
        self,
        db: DatabaseManager,
        device_service: DeviceService | None,
        *,
        event_config: EventConfig | None = None,
        sample_service: SampleResultService | None = None,
        apk_refresh_s: float = APK_REFRESH_S,
        apk_hold_s: float = APK_HOLD_S,
        gnss_refresh_s: float = GNSS_REFRESH_S,
    ) -> None:
        self.db = db
        self.device_service = device_service
        self.event_config = event_config or EventConfig()
        self.sample_service = sample_service or SampleResultService(db)
        self.apk_refresh_s = float(apk_refresh_s)
        self.apk_hold_s = float(apk_hold_s)
        self.gnss_refresh_s = float(gnss_refresh_s)
        self._dump_cache: _CachedDump | None = None
        self._sticky: _StickyIdentity | None = None
        self._gnss_at = 0.0
        self._detector = EventDetector(self.event_config)
        self._filter_key: tuple[int | None, int | None] = (None, None)
        self.last_error = ""

    # ------------------------------------------------------------------
    # 设备
    # ------------------------------------------------------------------
    def default_serial(self, preferred: str | None = None) -> str:
        if self.device_service is None:
            raise CollectorError("设备服务不可用（adb 未安装 / 未配置）")
        if preferred:
            return str(preferred)
        entries = [entry for entry in self.device_service.list_entries() if entry.state == "device"]
        if not entries:
            raise CollectorError("没有在线设备：请先在「设备连接」页连接手机")
        usb = [entry for entry in entries if not entry.is_wireless]
        return (usb or entries)[0].serial

    def reset(self, project_id: int | None = None, point_id: int | None = None) -> None:
        """切换工程/点位时重置差分状态机，避免跨点位误报切换事件。"""
        self._filter_key = (project_id, point_id)
        self._detector = EventDetector(self.event_config, point_id=point_id)

    # ------------------------------------------------------------------
    # 采样
    # ------------------------------------------------------------------
    def sample(
        self,
        serial: str | None = None,
        *,
        project_id: int | None = None,
        point_id: int | None = None,
        persist: bool = True,
        with_apk: bool | None = None,
    ) -> LiveSnapshot:
        """读一次设备并返回实时快照；事件按需写入 t_rf_event。

        with_apk=True/None 时按 5 秒节奏读一次辅助 APK（真实 PCI/CI/邻区），
        registry 仍然每次采样；APK 不可用只记录原因，不影响快照。
        APK 断源时沿用上一帧真实标识（见 `_apply_sticky`），避免界面在
        「PCI 42」和「—」之间来回跳。
        """
        key = (project_id, point_id)
        if key != self._filter_key:
            self.reset(project_id, point_id)
        if self.device_service is None:
            raise CollectorError("设备服务不可用（adb 未安装 / 未配置）")
        target = self.default_serial(serial)
        dump, apk_error, apk_at = self._read_cell_dump(target, with_apk)
        metrics = self.device_service.metrics(target, cell_dump=dump)
        if metrics is None:
            raise CollectorError("未解析到主卡注册状态：请确认手机已插卡并驻留 4G")
        identity_source, identity_note = (
            self._apply_sticky(target, metrics, dump, apk_error)
            if with_apk is not False
            else (metrics.identity_source, "")
        )

        self._detector.point_id = point_id
        new_events = self._detector.feed(metrics)
        persist_error = ""
        if new_events and persist and project_id is not None:
            try:
                self.sample_service.record_events(int(project_id), new_events)
            except Exception as exc:  # noqa: BLE001 - 实时刷新不能因写库失败中断
                persist_error = str(exc)
                self.last_error = persist_error

        return self._snapshot(
            target,
            metrics,
            project_id=project_id,
            point_id=point_id,
            events=new_events,
            persist_error=persist_error,
            apk_error=apk_error,
            apk_captured_at=apk_at,
            identity_source=identity_source,
            identity_note=identity_note,
            cell_dump=dump,
        )

    def _apply_sticky(
        self,
        serial: str,
        metrics: SampleMetrics,
        dump: CellDump | None,
        apk_error: str,
    ) -> tuple[str, str]:
        """APK 断源时保持上一帧真实标识/邻区，返回 `(identity_source, 界面提示)`。

        锁屏 / Doze 后 ``getAllCellInfo`` 会返回空，而 registry 在打码机型上
        没有 PCI/CI、邻区也只有电平没有 PCI。如果直接用这一帧，界面会从
        「PCI 42 + 2 个邻区」瞬间变成「—」，看起来像程序丢了数据。
        这里只在 APK 成功过、且距上次成功不超过 `apk_hold_s` 时回填；
        超过窗口就不再冒充实时值，只说明原因。
        """
        if dump is not None and metrics.identity_source == "apk" and metrics.pci is not None:
            self._sticky = _StickyIdentity(
                serial=serial,
                at=time.monotonic(),
                captured_at=metrics.captured_at.strftime(TIME_FORMAT),
                pci=metrics.pci,
                ci=metrics.ci,
                enb_id=metrics.enb_id,
                tac=metrics.tac,
                earfcn=metrics.earfcn,
                band=metrics.band,
                neighbors=tuple(
                    NeighborSample(
                        pci=item.pci,
                        earfcn=item.earfcn,
                        rsrp=item.rsrp,
                        rsrq=item.rsrq,
                        rssi=item.rssi,
                    )
                    for item in metrics.neighbors
                ),
            )
            return metrics.identity_source, ""

        sticky = self._sticky
        if sticky is None:
            return metrics.identity_source, ""
        if sticky.serial != serial or time.monotonic() - sticky.at > self.apk_hold_s:
            self._sticky = None
            return metrics.identity_source, ""
        if metrics.pci is not None:
            # registry 自己能给出 PCI，说明不是打码机型：实时值优先，不做回填
            return metrics.identity_source, ""

        filled = False
        for name in ("pci", "ci", "enb_id", "tac", "earfcn", "band"):
            value = getattr(sticky, name)
            if getattr(metrics, name) is None and value is not None:
                setattr(metrics, name, value)
                filled = True
        if sticky.neighbors and (
            not metrics.neighbors or all(item.pci is None for item in metrics.neighbors)
        ):
            metrics.neighbors = [
                NeighborSample(
                    pci=item.pci,
                    earfcn=item.earfcn,
                    rsrp=item.rsrp,
                    rsrq=item.rsrq,
                    rssi=item.rssi,
                )
                for item in sticky.neighbors
            ]
            filled = True
        if not filled:
            return metrics.identity_source, ""
        reason = apk_error or "辅助 APK 没有返回小区信息"
        return "apk_cached", f"辅助 APK 未就绪（{reason}），显示 {sticky.captured_at[-8:]} 的值"

    def _read_cell_dump(
        self, serial: str, with_apk: bool | None
    ) -> tuple[CellDump | None, str, str]:
        """辅助 APK 通道：返回 (dump, 失败原因, 读取时间)；不可用时安静降级。"""
        service = self.device_service
        reader = getattr(service, "cell_dump", None)
        if with_apk is False or reader is None or not getattr(service, "use_apk", False):
            return None, "", ""
        now = time.monotonic()
        cached = self._dump_cache
        if cached is not None and cached.fresh(serial, now, self.apk_refresh_s):
            if _dump_uses_service(cached.dump):
                # 手机端持续定位在跑：广播 dump 已经是新鲜值，不必再走 Activity
                self._gnss_at = now
            return cached.dump, cached.error, cached.captured_at
        # 20 秒一次前台定位：后台广播的 Loc 是缓存值（可能已过时几分钟），
        # 其余刷新仍走广播，避免每次都等 Activity + GNSS 的 2~3 秒。
        foreground = now - self._gnss_at >= self.gnss_refresh_s
        try:
            if foreground:
                try:
                    dump, error = reader(serial, foreground=True)
                except TypeError:
                    # 设备服务替身 / 旧实现没有 foreground 参数
                    dump, error = reader(serial)
            else:
                dump, error = reader(serial)
        except Exception as exc:  # noqa: BLE001 - APK 只是增强通道，不能中断实时采样
            dump, error = None, str(exc)
        if foreground and dump is not None:
            self._gnss_at = now
        elif _dump_uses_service(dump):
            # dump 的 gnss.source=service：PC 只读识别到手机前台服务在供数，
            # 后续 20 秒内继续用广播通道，避免每次刷新都等 Activity 的 2 秒
            self._gnss_at = now
        if dump is not None and not dump.ok:
            error = error or dump.error or "辅助 APK 返回失败"
            dump = None
        captured_at = ""
        if dump is not None:
            captured_at = (
                dump.captured_at.strftime(TIME_FORMAT)
                if isinstance(dump.captured_at, datetime)
                else ""
            )
        self._dump_cache = _CachedDump(
            serial, now, dump, (error or "").strip(), captured_at
        )
        return dump, self._dump_cache.error, captured_at

    # ------------------------------------------------------------------
    def _snapshot(
        self,
        serial: str,
        metrics: SampleMetrics,
        *,
        project_id: int | None,
        point_id: int | None,
        events: list[RfEvent],
        persist_error: str,
        apk_error: str = "",
        apk_captured_at: str = "",
        identity_source: str | None = None,
        identity_note: str = "",
        cell_dump: CellDump | None = None,
    ) -> LiveSnapshot:
        serving_earfcn = metrics.earfcn
        # 打码邻区（PCI=None）只剩电平，展示出来会被误当成真实邻区（频点也常缺失），
        # 这里直接过滤，只在提示里说明「另有 N 个被系统打码」。
        usable = [item for item in metrics.neighbors if item.pci is not None]
        masked_neighbors = len(metrics.neighbors) - len(usable)
        neighbors = tuple(
            LiveNeighbor(
                pci=item.pci,
                earfcn=item.earfcn,
                band=band_from_earfcn(item.earfcn),
                rsrp=item.rsrp,
                rsrq=item.rsrq,
                rssi=item.rssi,
                same_freq=(
                    item.earfcn is not None
                    and serving_earfcn is not None
                    and int(item.earfcn) == int(serving_earfcn)
                ),
                strong_interference=is_strong_interferer(
                    item.rsrp,
                    metrics.rsrp,
                    metrics.sinr,
                    item.earfcn,
                    serving_earfcn,
                ),
            )
            for item in sorted(
                usable,
                key=lambda value: (value.rsrp is None, -(value.rsrp or -999.0)),
            )
        )
        return LiveSnapshot(
            serial=serial,
            captured_at=metrics.captured_at.strftime(TIME_FORMAT),
            in_service=metrics.in_service,
            network_mode=metrics.network_mode,
            rsrp=metrics.rsrp,
            rsrq=metrics.rsrq,
            sinr=metrics.sinr,
            rssi=metrics.rssi,
            level=metrics.level,
            pci=metrics.pci,
            ci=metrics.ci,
            enb_id=metrics.enb_id,
            tac=metrics.tac,
            earfcn=metrics.earfcn,
            band=metrics.band,
            bandwidth=metrics.bandwidth,
            ta=metrics.ta,
            mcc=metrics.mcc,
            mnc=metrics.mnc,
            plmn=metrics.plmn,
            operator_code=metrics.operator,
            phone_id=metrics.phone_id,
            call_state=metrics.call_state,
            identity_source=identity_source or metrics.identity_source,
            identity_note=identity_note,
            apk_error=apk_error,
            apk_captured_at=apk_captured_at,
            gnss=cell_dump.gnss if cell_dump is not None else None,
            neighbors=neighbors,
            masked_neighbors=masked_neighbors,
            events=tuple(_live_event(event) for event in events),
            project_id=project_id,
            point_id=point_id,
            persist_error=persist_error,
            operator_alpha=metrics.operator_alpha,
        )


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _dump_uses_service(dump: CellDump | None) -> bool:
    """手机端前台持续定位是否供数（只根据 dump 内容判断，不再额外调用 adb）。"""
    return bool(dump is not None and dump.gnss is not None and dump.gnss.source == "service")


def is_strong_interferer(
    neighbor_rsrp: float | None,
    serving_rsrp: float | None,
    serving_sinr: float | None,
    neighbor_earfcn: int | None,
    serving_earfcn: int | None,
) -> bool:
    """同频邻区电平足够强、且与服务小区接近（或主服 SINR 差）时判为强干扰。"""
    if neighbor_rsrp is None:
        return False
    if neighbor_earfcn is None or serving_earfcn is None or int(neighbor_earfcn) != int(serving_earfcn):
        return False
    if float(neighbor_rsrp) < STRONG_INTERFERER_RSRP:
        return False
    if serving_sinr is not None and float(serving_sinr) <= STRONG_INTERFERER_SINR:
        return True
    if serving_rsrp is not None and float(neighbor_rsrp) >= float(serving_rsrp) - STRONG_INTERFERER_MARGIN:
        return True
    return False


def _live_event(event: RfEvent) -> LiveEvent:
    detail: dict[str, object] = {}
    try:
        payload = json.loads(event.event_detail or "{}")
        if isinstance(payload, dict):
            detail = payload
    except (TypeError, json.JSONDecodeError):
        detail = {}
    return LiveEvent(
        event_time=str(event.event_time or ""),
        event_type=str(event.event_type or "other"),
        label=str(detail.get("label") or event.event_type or "事件"),
        message=str(detail.get("message") or ""),
        rsrp=_as_float(detail.get("rsrp")),
        sinr=_as_float(detail.get("sinr")),
    )


def _as_float(value: object) -> float | None:
    try:
        return float(value) if value is not None else None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


