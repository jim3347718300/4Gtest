"""采集编排：设备 -> 采样 -> 聚合 -> 事务提交。

只通过 services 层落库（SampleResultService / ProjectService），不直接写 SQL：
    * 提交成功：整个采样点一个事务，成功后点位 done
    * 采集失败：点位置 failed 并抛出中文异常，方便界面提示与断点续测
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from collector.adb_client import AdbClient
from collector.apk_probe import GNSS_MIN_VERSION, PHOTO_MIN_VERSION, ApkProbe, ApkStatus
from collector.config import CollectorConfig
from collector.device import (
    DeviceEntry,
    DeviceInfo,
    DeviceInspector,
    WirelessConnector,
    WirelessEndpoint,
    list_devices,
)
from collector.errors import CollectorError
from collector.events import EventConfig, EventDetector, event_summary
from collector.merge import SampleMetrics, aggregate_point, build_gnss, extract_metrics
from collector.probe import probe as probe_device
from collector.sampler import RegistrySampler, SampleRecord
from collector.stats import mode_of
from collector.vendor_profiles import VendorProfile, capability_report, profile_for
from db.database import DatabaseManager
from db.exceptions import RecordNotFoundError
from db.models import TIME_FORMAT, RfEvent
from services.project_service import ProjectService
from services.query_service import QueryService
from services.sample_service import SampleResult, SampleResultService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CollectProgress:
    """采样进度（界面可直接绑定，不依赖数据库）。"""

    index: int
    total: int
    captured_at: str | None = None
    rsrp: float | None = None
    rsrq: float | None = None
    sinr: float | None = None
    rssi: float | None = None
    band: str | None = None
    earfcn: int | None = None
    pci: int | None = None
    in_service: bool = False
    events: int = 0
    effective_interval_ms: int = 0
    message: str = ""
    bandwidth: float | None = None
    tx_power: float | None = None
    level: int | None = None
    ta: int | None = None

    def line(self) -> str:
        parts = [f"[{self.index}/{self.total}]"]
        if self.captured_at:
            parts.append(self.captured_at)
        if self.message:
            parts.append(self.message)
        else:
            parts.append(f"RSRP={self.rsrp}dBm" if self.rsrp is not None else "RSRP=--")
            parts.append(f"RSRQ={self.rsrq}dB" if self.rsrq is not None else "RSRQ=--")
            parts.append(f"SINR={self.sinr}dB" if self.sinr is not None else "SINR=--")
            parts.append(f"{self.band or '--'}@{self.earfcn if self.earfcn is not None else '--'}")
            if self.bandwidth is not None:
                parts.append(f"{self.bandwidth:g}MHz")
            if self.pci is not None:
                parts.append(f"PCI={self.pci}")
            if not self.in_service:
                parts.append("未驻网")
            if self.events:
                parts.append(f"事件+{self.events}")
        return "  ".join(str(part) for part in parts)


@dataclass
class CollectOutcome:
    """一次点位采集的结果摘要（CLI 打印 / 界面展示 / 单测断言）。"""

    point_id: int
    project_id: int
    requested_samples: int = 0
    valid_samples: int = 0
    failed_samples: int = 0
    serving_rows: int = 0
    neighbor_rows: int = 0
    gnss_rows: int = 0
    satellite_rows: int = 0
    gnss_summary: str = ""
    event_count: int = 0
    commit: dict[str, int] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    effective_interval_ms: int = 0
    duration_s: float = 0.0
    device: DeviceInfo | None = None
    events: list[RfEvent] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        rsrp = (self.stats.get("rsrp") or {}).get("avg")
        rsrq = (self.stats.get("rsrq") or {}).get("avg")
        sinr = (self.stats.get("sinr") or {}).get("avg")
        lines = [
            f"采样点 {self.point_id} 完成：有效 {self.valid_samples}/{self.requested_samples} 样本，"
            f"耗时 {self.duration_s:.1f}s（实际间隔 {self.effective_interval_ms}ms）",
            f"服务小区 {self.serving_rows} 行，邻区 {self.neighbor_rows} 行，事件 {self.event_count} 条",
            f"平均 RSRP={rsrp}dBm  RSRQ={rsrq}dB  SINR={sinr}dB",
        ]
        if self.gnss_summary:
            lines.append(f"GNSS：{self.gnss_summary}（卫星 {self.satellite_rows} 颗）")
        if self.missing:
            lines.append("本机型未采集到：" + "、".join(self.missing))
        for warning in self.warnings:
            lines.append(f"提示：{warning}")
        return "\n".join(lines)



class CollectService:
    """采集器对外唯一入口（CLI 与界面都只调这里）。"""

    def __init__(
        self,
        db: DatabaseManager,
        config: CollectorConfig | None = None,
        *,
        client: AdbClient | None = None,
        event_config: EventConfig | None = None,
        sample_service: SampleResultService | None = None,
        project_service: ProjectService | None = None,
        query_service: QueryService | None = None,
    ) -> None:
        self.db = db
        self.config = config or CollectorConfig.from_env()
        self.client = client or AdbClient.from_config(self.config)
        self.sample_service = sample_service or SampleResultService(db)
        self.project_service = project_service or ProjectService(db)
        self.query_service = query_service or QueryService(db)
        self.event_config = event_config or EventConfig()
        self._device_info: DeviceInfo | None = None
        self._profile: VendorProfile | None = None
        self._apk_probe: ApkProbe | None = None

    # ------------------------------------------------------------------
    # 设备
    # ------------------------------------------------------------------
    def devices(self) -> list[DeviceEntry]:
        return list_devices(self.client)

    def device_info(self, refresh: bool = False) -> DeviceInfo:
        """读取设备档案并识别厂商口径（一次 getprop，结果缓存）。"""
        if self._device_info is not None and not refresh:
            return self._device_info
        serial = self.client.require_device()
        if self.client.serial != serial:
            self.client = self.client.with_serial(serial)
        info = DeviceInspector(self.client).info(serial)
        self._device_info = info
        self._profile = profile_for(info.manufacturer, info.brand, info.model)
        logger.info("采集设备：%s（厂商口径 %s，SDK %s）", info.label, self._profile.key, info.sdk)
        return info

    @property
    def profile(self) -> VendorProfile:
        if self._profile is None:
            self.device_info()
        assert self._profile is not None
        return self._profile

    def capabilities(self) -> dict[str, Any]:
        info = self.device_info()
        return capability_report(self.profile, info.sdk, apk_ready=self.apk_status().ready)

    # ------------------------------------------------------------------
    # 辅助 APK（PCI/CI 通道）
    # ------------------------------------------------------------------
    @property
    def apk_probe(self) -> ApkProbe:
        if self._apk_probe is None:
            self._apk_probe = ApkProbe(self.client, timeout_s=max(10.0, self.config.shell_timeout_s))
        return self._apk_probe

    def apk_status(self, refresh: bool = False) -> ApkStatus:
        """检测辅助 APK 安装/授权/定位开关（结果缓存，refresh=True 重新检测）。"""
        if not self.config.use_apk:
            return ApkStatus(installed=False, reason="已关闭辅助 APK（--no-apk / FG_USE_APK=0）")
        return self.apk_probe.status(refresh=refresh)

    def apk_install(self, apk_path: str | Path) -> str:
        """安装辅助 APK（-g 自动授权），返回 adb 输出。"""
        message = self.apk_probe.install(apk_path)
        logger.info("辅助 APK 安装完成：%s", message)
        return message

    def apk_dump(self, out_path: str | Path | None = None) -> Any:
        """触发一次 APK dump；给定路径时把原始 JSON 落盘。"""
        status = self.apk_status(refresh=True)
        if not status.installed:
            raise CollectorError(status.describe())
        if out_path is not None:
            saved = self.apk_probe.dump_to_file(out_path)
            logger.info("APK 原始 JSON 已保存：%s", saved)
            return saved
        dump, error = self.apk_probe.read_dump()
        if dump is None:
            raise CollectorError(error or "辅助 APK 无输出")
        return dump

    def _sampling_apk(self) -> ApkProbe | None:
        """采样时是否挂上 APK 通道（未就绪就纯 registry，绝不阻塞采样）。"""
        if not self.config.use_apk:
            return None
        status = self.apk_status()
        if not status.ready:
            logger.info("辅助 APK 未就绪，降级为纯 registry：%s", status.describe())
            return None
        return self.apk_probe

    def pair_wireless(self) -> WirelessEndpoint:
        """USB 连着时切成 WiFi：adb tcpip -> 读 wlan0 -> connect。"""
        connector = WirelessConnector(self.client, self.config.tcpip_port)
        endpoint = connector.enable()
        self.client = self.client.with_serial(endpoint.serial)
        self._device_info = None
        logger.info("已切换 WiFi 连接：%s", endpoint.describe())
        return endpoint

    def connect_wireless(self, host: str | None = None) -> WirelessEndpoint:
        """按 mDNS / 设备自报地址 / 指定 IP 重新连上设备。"""
        connector = WirelessConnector(self.client, self.config.tcpip_port)
        endpoint = connector.resolve(preferred_host=host)
        if endpoint is None:
            raise CollectorError("未找到可用的 WiFi 端点：请确认手机与电脑在同一网段，或用 USB 执行 pair")
        message = connector.connect(endpoint)
        logger.info("adb connect %s -> %s", endpoint.serial, message)
        self.client = self.client.with_serial(endpoint.serial)
        self._device_info = None
        return endpoint

    def probe(self, out_dir: Path | None = None) -> dict[str, Path]:
        """把现场原始报文落盘（标定正则 / 复核问题用）。"""
        self.device_info()
        saved = probe_device(self.client, out_dir or self.config.probe_dir, timeout_s=self.config.shell_timeout_s * 2)
        logger.info("原始报文已保存到 %s（%d 份）", out_dir or self.config.probe_dir, len(saved))
        return saved


    # ------------------------------------------------------------------
    # 采样提交
    # ------------------------------------------------------------------
    def collect_point(
        self,
        point_id: int,
        *,
        count: int | None = None,
        interval_ms: int | None = None,
        replace: bool = True,
        mark_done: bool = True,
        on_progress: Callable[[CollectProgress], None] | None = None,
        stop_event: threading.Event | None = None,
        sample_callback: Callable[[SampleMetrics, list[RfEvent]], None] | None = None,
    ) -> CollectOutcome:
        """采一个点位：N 次快照 -> 聚合 -> 一个事务写入（失败标 failed）。

        mark_done=False 供自动化测试引擎使用：射频数据先落库，但点位保持
        「测试中」，等后续 Ping/速率/拨测步骤结束后再统一标记 done。

        sample_callback 是逐样本钩子（schema v5 轨迹采集用）：每个有效样本
        提取完成后立即调用，参数为 SampleMetrics 和本次新检测到的事件；
        回调异常会向调用方抛出，避免轨迹静默丢失。
        """
        point = self.db.query_one("SELECT * FROM t_sample_point WHERE point_id = ?", (point_id,))
        if point is None:
            raise RecordNotFoundError(f"采样点不存在：point_id={point_id}")
        project_id = int(point["project_id"])
        total = int(count if count is not None else self.config.sample_count)
        interval = int(interval_ms if interval_ms is not None else self.config.interval_ms)

        started = time.perf_counter()
        info = self.device_info()
        apk_status = self.apk_status()
        apk_probe = self._sampling_apk()
        metrics: list[SampleMetrics] = []
        events: list[RfEvent] = []
        failed = 0
        detector = EventDetector(self.event_config, point_id=point_id)
        self.project_service.set_point_status(point_id, "testing")

        sampler = RegistrySampler(
            self.client,
            interval_ms=interval,
            timeout_s=self.config.shell_timeout_s,
            apk_probe=apk_probe,
        )

        def handle(record: SampleRecord) -> None:
            nonlocal failed
            if not record.ok:
                failed += 1
                logger.warning("采样失败 #%s：%s", record.index + 1, record.error)
                if on_progress is not None:
                    on_progress(
                        CollectProgress(
                            index=record.index + 1,
                            total=total,
                            captured_at=record.captured_at.strftime(TIME_FORMAT),
                            events=len(events),
                            effective_interval_ms=sampler.effective_interval_ms,
                            message=f"采样失败：{record.error}",
                        )
                    )
                return
            sample = extract_metrics(record.snapshot, index=record.index, cell_dump=record.cell_dump)
            if sample is None:
                failed += 1
                return
            metrics.append(sample)
            new_events = detector.feed(sample)
            events.extend(new_events)
            if sample_callback is not None:
                sample_callback(sample, new_events)
            if on_progress is not None:
                on_progress(
                    CollectProgress(
                        index=record.index + 1,
                        total=total,
                        captured_at=sample.captured_at.strftime(TIME_FORMAT),
                        rsrp=sample.rsrp,
                        rsrq=sample.rsrq,
                        sinr=sample.sinr,
                        rssi=sample.rssi,
                        band=sample.band,
                        earfcn=sample.earfcn,
                        pci=sample.pci,
                        bandwidth=sample.bandwidth,
                        level=sample.level,
                        ta=sample.ta,
                        in_service=sample.in_service,
                        events=len(events),
                        effective_interval_ms=sampler.effective_interval_ms,
                    )
                )

        try:
            sampler.collect(total, on_sample=handle, stop_event=stop_event)
        except Exception:
            self._mark_failed(point_id)
            raise
        events.extend(detector.finish())

        # 广播通道在 Android 10+ 属于后台，定位只能拿到缓存值（可能还是上一个点位的）。
        # 采样结束后用 Activity 通道补一次前台定位；失败不影响已采到的射频数据。
        if apk_probe is not None and metrics:
            try:
                fresh_dump, _fresh_error = apk_probe.read_dump(
                    datetime.now(), foreground=True
                )
            except Exception:  # noqa: BLE001
                fresh_dump = None
            if fresh_dump is not None and fresh_dump.gnss is not None:
                metrics[-1].gnss = fresh_dump.gnss

        valid = [sample for sample in metrics if sample.valid]
        if not valid:
            self._mark_failed(point_id)
            raise CollectorError(
                f"采样点 {point_id} 未采集到任何有效电平（{total} 次尝试，失败 {failed} 次）："
                "请确认手机已插卡、驻留 4G，并且亮屏解锁"
            )


        gnss_row, gnss_sats = build_gnss(metrics, point_id=point_id)
        meta: dict[str, Any] = {
            "device": info.as_dict(),
            "vendor": capability_report(self.profile, info.sdk, apk_ready=apk_status.ready),
            "apk": apk_status.as_dict(),
            "gnss": (
                json.loads(gnss_row.raw_json)
                if gnss_row is not None and gnss_row.raw_json
                else None
            ),
            "sampling": {
                "source": "dumpsys telephony.registry" + (" + apk:getAllCellInfo" if apk_probe else ""),
                "identity_source": mode_of([s.identity_source for s in valid]) or "registry",
                "requested_interval_ms": interval,
                "effective_interval_ms": sampler.effective_interval_ms,
                "rtt_ms_avg": sampler.rtt_ms_avg,
                "requested_samples": total,
                "valid_samples": len(valid),
                "failed_samples": failed,
                "apk_enabled": apk_probe is not None and sampler.apk_enabled,
            },
        }
        serving_rows, neighbor_rows, stats = aggregate_point(metrics, point_id=point_id, meta=meta)
        missing = _missing_from_json(serving_rows[0].raw_json) if serving_rows else []

        result = SampleResult(
            point_id=point_id,
            sample_time=datetime.now().strftime(TIME_FORMAT),
            serving=serving_rows,
            neighbors=neighbor_rows,
            events=events,
            gnss=gnss_row,
            satellites=gnss_sats,
        )
        commit = self.sample_service.commit_sample_result(
            result, replace=replace, mark_done=mark_done
        )
        duration = round(time.perf_counter() - started, 2)

        warnings: list[str] = []
        if sampler.rate_limited:
            warnings.append(
                f"adb 往返 {sampler.rtt_ms_avg}ms，实际采样间隔已放宽到 {sampler.effective_interval_ms}ms"
            )
        if "pci" in missing:
            if self.config.use_apk and not apk_status.ready:
                warnings.append(
                    f"PCI/CI 未采集到：{apk_status.describe()}；手机 Android {info.android_release}"
                    f"（SDK {info.sdk}）已对 dumpsys 强制打码"
                )
            else:
                warnings.append(
                    f"本机 Android {info.android_release}（SDK {info.sdk}）对 PCI/CI/TAC/EARFCN 强制打码，"
                    "这些字段按空值入库（raw_json.missing 已标注）"
                )
        if apk_probe is not None and sampler.apk_disabled_reason:
            warnings.append(f"辅助 APK 采样中失败已降级：{sampler.apk_disabled_reason}")
        gnss_summary = ""
        if gnss_row is not None:
            if gnss_row.latitude is not None and gnss_row.longitude is not None:
                gnss_summary = f"{float(gnss_row.latitude):.6f}, {float(gnss_row.longitude):.6f}"
            elif gnss_row.satellite_count:
                gnss_summary = f"无定位（可见卫星 {gnss_row.satellite_count}）"
        elif apk_probe is not None and not apk_status.supports_gnss:
            warnings.append(
                f"未记录 GPS 坐标：辅助 APK v{apk_status.version or '?'} 不具备定位采集能力"
                f"（1.0.0 只上报小区），请升级到 {GNSS_MIN_VERSION}+（推荐 {PHOTO_MIN_VERSION}）后复测"
            )
        elif apk_probe is not None:
            warnings.append(
                "未采集到 GNSS 定位：请确认手机定位开关已打开、手机在室外或窗边，"
                "并已安装 v1.2+ 辅助 APK"
            )
        outcome = CollectOutcome(
            point_id=point_id,
            project_id=project_id,
            requested_samples=total,
            valid_samples=len(valid),
            failed_samples=failed,
            serving_rows=len(serving_rows),
            neighbor_rows=len(neighbor_rows),
            gnss_rows=1 if gnss_row is not None else 0,
            satellite_rows=len(gnss_sats),
            gnss_summary=gnss_summary,
            event_count=len(events),
            commit=commit,
            missing=missing,
            stats=stats,
            effective_interval_ms=sampler.effective_interval_ms,
            duration_s=duration,
            device=info,
            events=events,
            warnings=warnings,
        )
        logger.info("点位采集完成：%s", outcome.summary().replace("\n", " | "))
        return outcome


    # ------------------------------------------------------------------
    # 批量 / 连续
    # ------------------------------------------------------------------
    def collect_next(
        self,
        project_id: int,
        *,
        count: int | None = None,
        interval_ms: int | None = None,
        replace: bool = True,
        on_progress: Callable[[CollectProgress], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> CollectOutcome | None:
        """断点续测：取下一个待测/失败点位并采集（没有剩余点位返回 None）。"""
        point = self.project_service.resume_point(project_id)
        if point is None:
            return None
        return self.collect_point(
            int(point["point_id"]),
            count=count,
            interval_ms=interval_ms,
            replace=replace,
            on_progress=on_progress,
            stop_event=stop_event,
        )

    def collect_project(
        self,
        project_id: int,
        *,
        count: int | None = None,
        interval_ms: int | None = None,
        replace: bool = True,
        limit: int | None = None,
        continue_on_error: bool = True,
        on_progress: Callable[[CollectProgress], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> list[CollectOutcome]:
        """按导入顺序连续采集整个工程（自动跳过已完成的点）。"""
        self.project_service.require_project(project_id)
        outcomes: list[CollectOutcome] = []
        while limit is None or len(outcomes) < int(limit):
            if stop_event is not None and stop_event.is_set():
                break
            point = self.project_service.resume_point(project_id)
            if point is None:
                break
            point_id = int(point["point_id"])
            try:
                outcomes.append(
                    self.collect_point(
                        point_id,
                        count=count,
                        interval_ms=interval_ms,
                        replace=replace,
                        on_progress=on_progress,
                        stop_event=stop_event,
                    )
                )
            except CollectorError as exc:
                logger.error("采样点 %s 采集失败：%s", point_id, exc)
                if not continue_on_error:
                    raise
        return outcomes

    def continuous(
        self,
        *,
        count: int = 0,
        interval_ms: int | None = None,
        sleep: bool = True,
        on_progress: Callable[[CollectProgress], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> list[SampleMetrics]:
        """实时监测（不入库）：count=0 表示一直采到 stop_event。"""
        interval = int(interval_ms if interval_ms is not None else self.config.interval_ms)
        self.device_info()
        apk_probe = self._sampling_apk()
        sampler = RegistrySampler(
            self.client,
            interval_ms=interval,
            timeout_s=self.config.shell_timeout_s,
            apk_probe=apk_probe,
        )
        metrics: list[SampleMetrics] = []
        index = 0
        total = int(count) if count and count > 0 else 0
        while total == 0 or index < total:
            if stop_event is not None and stop_event.is_set():
                break
            record = sampler.read_once(index)
            sample = extract_metrics(record.snapshot, index, record.cell_dump) if record.ok else None
            if sample is not None:
                metrics.append(sample)
            if on_progress is not None:
                if sample is None:
                    on_progress(
                        CollectProgress(
                            index=index + 1,
                            total=total,
                            captured_at=record.captured_at.strftime(TIME_FORMAT),
                            effective_interval_ms=sampler.effective_interval_ms,
                            message=f"采样失败：{record.error}",
                        )
                    )
                else:
                    on_progress(
                        CollectProgress(
                            index=index + 1,
                            total=total,
                            captured_at=sample.captured_at.strftime(TIME_FORMAT),
                            rsrp=sample.rsrp,
                            rsrq=sample.rsrq,
                            sinr=sample.sinr,
                            band=sample.band,
                            earfcn=sample.earfcn,
                            pci=sample.pci,
                            bandwidth=sample.bandwidth,
                            level=sample.level,
                            ta=sample.ta,
                            in_service=sample.in_service,
                            effective_interval_ms=sampler.effective_interval_ms,
                        )
                    )
            index += 1
            if sleep:
                wait_s = max(0.0, (sampler.effective_interval_ms - record.cost_ms) / 1000.0)
                if stop_event is not None:
                    stop_event.wait(wait_s)
                else:
                    time.sleep(wait_s)
        return metrics

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _mark_failed(self, point_id: int) -> None:
        try:
            self.project_service.set_point_status(point_id, "failed")
        except Exception:  # pragma: no cover - 数据库不可用时只记日志
            logger.exception("标记采样点失败状态出错：point_id=%s", point_id)


def _missing_from_json(raw: str | None) -> list[str]:
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return []
    return [str(item) for item in payload.get("missing", [])]


def print_progress(progress: CollectProgress) -> None:
    """CLI 默认进度输出（界面层可换成自己的回调）。"""
    print(progress.line(), flush=True)


def summarize_events(events: list[RfEvent]) -> list[str]:
    return [event_summary(event) for event in events]

