"""快照 -> 采样指标 -> 聚合入库模型（ServingCell / NeighborCell）。

聚合口径（写进 raw_json.stats，界面和导出可复用）：
    数值字段  均值 / 最小值 / 最大值 / 标准差（MAD 剔除离群点，见 stats.py）
    标识字段  众数（同一采样点内 PCI/频点很少变；变了会按 (pci, earfcn) 拆成多行）
    sample_count 有效样本数（拿不到电平的样本不计入，也不写 0）
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

from collector.parsers.cellinfo_json import CellDump, CellDumpCell, GnssFix
from collector.parsers.earfcn import bandwidth_from_khz, band_from_earfcn, earfcn_ul_from_dl
from collector.parsers.registry import RegistrySnapshot
from collector.parsers.text_utils import norm_plmn, operator_from_plmn
from collector.stats import mode_of, ratio_matching, summarize
from db.models import TIME_FORMAT, GnssSample, GnssSatellite, NeighborCell, ServingCell

STREAM_FIELDS = (
    "prb_count",
    "mimo_rank",
    "dl_modulation",
    "ul_modulation",
    "bler",
    "mac_throughput",
    "tx_power",
)

# 定位时效上限：超过 5 分钟的缓存坐标宁可不写，也不把上一个点位的坐标记到新点位上
MAX_GNSS_AGE_S = 300.0


@dataclass
class NeighborSample:
    """一次采样里的一条邻区测量（打码机型 pci/earfcn 为 None）。"""

    pci: int | None = None
    earfcn: int | None = None
    rsrp: float | None = None
    rsrq: float | None = None
    rssi: float | None = None


@dataclass
class SampleMetrics:
    """单个采样时刻、主卡的关键指标。"""

    index: int
    captured_at: datetime
    valid: bool = False
    in_service: bool = False
    phone_id: int | None = None
    network_mode: str = "LTE"
    rsrp: float | None = None
    rsrq: float | None = None
    sinr: float | None = None
    rssi: float | None = None
    level: int | None = None
    ta: int | None = None
    pci: int | None = None
    ci: int | None = None
    enb_id: int | None = None
    tac: int | None = None
    earfcn: int | None = None
    band: str | None = None
    bandwidth: float | None = None
    mcc: int | None = None
    mnc: str | None = None
    plmn: str | None = None
    operator_alpha: str = ""
    call_state: int | None = None
    disconnect_cause: int | None = None
    radio_on: bool | None = None
    identity_source: str = "registry"
    sub_id: int | None = None
    gnss: GnssFix | None = None
    neighbors: list[NeighborSample] = field(default_factory=list)

    @property
    def operator(self) -> str | None:
        # English: some registry rows expose MCC/MNC separately but no PLMN.
        # Reconstruct it so display and exports still identify the operator.
        plmn = self.plmn
        if not plmn and self.mcc is not None and self.mnc:
            plmn = f"{self.mcc}{self.mnc}"
        return operator_from_plmn(plmn)

    def as_series_row(self) -> dict[str, Any]:
        """写进 raw_json.series 的一行（只留有用字段，控制体积）。"""
        return {
            "t": self.captured_at.strftime("%H:%M:%S"),
            "rsrp": self.rsrp,
            "rsrq": self.rsrq,
            "sinr": self.sinr,
            "rssi": self.rssi,
            "earfcn": self.earfcn,
            "band": self.band,
            "pci": self.pci,
            "ci": self.ci,
            "in_service": self.in_service,
            "call": self.call_state,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "captured_at": self.captured_at.strftime(TIME_FORMAT),
            "valid": self.valid,
            "in_service": self.in_service,
            "phone_id": self.phone_id,
            "network_mode": self.network_mode,
            "rsrp": self.rsrp,
            "rsrq": self.rsrq,
            "sinr": self.sinr,
            "rssi": self.rssi,
            "level": self.level,
            "ta": self.ta,
            "pci": self.pci,
            "ci": self.ci,
            "tac": self.tac,
            "earfcn": self.earfcn,
            "band": self.band,
            "bandwidth": self.bandwidth,
            "mcc": self.mcc,
            "mnc": self.mnc,
            "plmn": self.plmn,
            "call_state": self.call_state,
            "radio_on": self.radio_on,
            "identity_source": self.identity_source,
            "sub_id": self.sub_id,
            "gnss": self.gnss.as_dict() if self.gnss is not None else None,
        }



def extract_metrics(
    snapshot: RegistrySnapshot,
    index: int = 0,
    cell_dump: CellDump | None = None,
) -> SampleMetrics | None:
    """从一次注册表快照提炼主卡指标；没有可用手机时返回 None。

    传入 APK dump 时，用它的真实 PCI/CI/TAC/EARFCN/邻区覆盖打码字段
    （信号类字段只在 registry 缺失时才补），并把 identity_source 标为 apk。
    """
    phone = snapshot.serving_phone()
    if phone is None:
        return None
    identity = phone.best_identity
    plmn = phone.service.operator_plmn
    mcc = identity.mcc if identity else None
    mnc = identity.mnc if identity else None
    if mcc is None:
        mcc, mnc = norm_plmn(plmn)
    earfcn = phone.earfcn
    display = (phone.display_network or "").upper()
    metrics = SampleMetrics(
        index=index,
        captured_at=snapshot.captured_at,
        in_service=phone.service.in_service,
        phone_id=phone.phone_id,
        network_mode="LTE-A" if "CA" in display else "LTE",
        rsrp=phone.signal.rsrp,
        rsrq=phone.signal.rsrq,
        sinr=phone.signal.sinr,
        rssi=phone.signal.rssi,
        level=phone.signal.level,
        ta=phone.signal.ta,
        pci=identity.pci if identity else None,
        ci=identity.ci if identity else None,
        enb_id=identity.enb_id if identity else None,
        tac=identity.tac if identity else None,
        earfcn=earfcn,
        band=phone.band or band_from_earfcn(earfcn),
        bandwidth=(
            identity.bandwidth_mhz
            if identity is not None and identity.bandwidth_mhz
            else phone.service.bandwidth_mhz
        ),
        mcc=mcc,
        mnc=mnc,
        plmn=plmn,
        # English: alpha is display-only; it never replaces the numeric PLMN.
        operator_alpha=(
            phone.service.operator_alpha_long or phone.service.operator_alpha_short or ""
        ),
        call_state=phone.call.call_state,
        disconnect_cause=phone.call.disconnect_cause,
        radio_on=(None if phone.radio_power is None else bool(phone.radio_power)),
        neighbors=[
            NeighborSample(
                pci=cell.identity.pci if cell.identity else None,
                earfcn=(cell.identity.earfcn if cell.identity else None) or earfcn,
                rsrp=cell.signal.rsrp,
                rsrq=cell.signal.rsrq,
                rssi=cell.signal.rssi,
            )
            for cell in phone.neighbor_cells
        ],
    )
    metrics.valid = metrics.rsrp is not None or metrics.rssi is not None
    if cell_dump is not None:
        _apply_cell_dump(metrics, cell_dump)
    return metrics


def _apply_cell_dump(metrics: SampleMetrics, dump: CellDump) -> bool:
    """用 APK 的真实小区标识覆盖打码字段；返回是否有可用的主小区。"""
    if dump.gnss is not None:
        metrics.gnss = dump.gnss
    sub = dump.serving_sub()
    cell: CellDumpCell | None = sub.serving_cell if sub is not None else None
    if cell is None:
        return False
    if not cell.masked:
        metrics.pci = cell.pci
        metrics.ci = cell.ci
        metrics.enb_id = cell.enb_id
        metrics.tac = cell.tac
        metrics.identity_source = "apk"
    if cell.earfcn is not None:
        metrics.earfcn = cell.earfcn
    if cell.band:
        metrics.band = cell.band
    if cell.bandwidth_mhz:
        metrics.bandwidth = cell.bandwidth_mhz
    elif sub is not None and sub.bandwidths_khz:
        metrics.bandwidth = bandwidth_from_khz(sub.bandwidths_khz[0])
    if cell.mcc is not None:
        metrics.mcc = cell.mcc
    if cell.mnc:
        metrics.mnc = cell.mnc
    if sub is not None:
        metrics.sub_id = sub.sub_id
    for name in ("rsrp", "rsrq", "rssi", "sinr", "level", "ta"):
        if getattr(metrics, name) is not None:
            continue
        value = getattr(cell, name)
        if value is None and sub is not None and sub.signal:
            value = sub.signal.get(name)
        if value is not None:
            setattr(metrics, name, value)
    if not cell.masked:
        neighbors = [
            NeighborSample(
                pci=item.pci,
                earfcn=item.earfcn or metrics.earfcn,
                rsrp=item.rsrp,
                rsrq=item.rsrq,
                rssi=item.rssi,
            )
            for item in dump.neighbors()
        ]
        if neighbors:
            metrics.neighbors = neighbors
    metrics.valid = metrics.rsrp is not None or metrics.rssi is not None
    return True


def missing_fields(samples: Sequence[SampleMetrics]) -> list[str]:
    """本机型/本口径下拿不到的字段，写进 raw_json.missing，界面提示"未采集到"而非 0。"""
    missing: list[str] = []
    if all(sample.pci is None for sample in samples):
        missing.append("pci")
    if all(sample.ci is None for sample in samples):
        missing.extend(["ci", "enb_id"])
    if all(sample.tac is None for sample in samples):
        missing.append("tac")
    if all(sample.earfcn is None for sample in samples):
        missing.append("earfcn_dl")
    if all(not any(n.pci is not None for n in sample.neighbors) for sample in samples):
        missing.append("neighbors.pci")
    if all(sample.gnss is None or not sample.gnss.has_fix for sample in samples):
        missing.append("gnss")
    missing.extend(STREAM_FIELDS)
    return missing


def _serving_groups(samples: Sequence[SampleMetrics]) -> dict[tuple[Any, ...], list[SampleMetrics]]:
    """按 (pci, earfcn) 分组；打码机型按 (band, earfcn) 聚成一组。"""
    groups: dict[tuple[Any, ...], list[SampleMetrics]] = {}
    for sample in samples:
        key: tuple[Any, ...]
        if sample.pci is not None:
            key = ("pci", sample.pci, sample.earfcn)
        else:
            key = ("masked", sample.band, sample.earfcn)
        groups.setdefault(key, []).append(sample)
    return groups


def aggregate_serving(
    samples: Sequence[SampleMetrics],
    *,
    point_id: int,
    meta: dict[str, Any] | None = None,
) -> tuple[list[ServingCell], dict[str, Any]]:
    """采样序列 -> 服务小区行（可能多行）+ 统计汇总。"""
    valid = [sample for sample in samples if sample.valid]
    if not valid:
        return [], {}
    missing = missing_fields(samples)
    stats = {
        "rsrp": summarize([s.rsrp for s in valid]).as_dict(),
        "rsrq": summarize([s.rsrq for s in valid]).as_dict(),
        "sinr": summarize([s.sinr for s in valid]).as_dict(),
        "rssi": summarize([s.rssi for s in valid]).as_dict(),
        "level": summarize([s.level for s in valid]).as_dict(),
    }
    rows: list[ServingCell] = []
    for group in _serving_groups(valid).values():
        last = group[-1]
        earfcn = _as_int(mode_of([s.earfcn for s in group]))
        rows.append(
            ServingCell(
                point_id=point_id,
                sample_time=last.captured_at.strftime(TIME_FORMAT),
                network_mode=mode_of([s.network_mode for s in group]) or "LTE",
                mcc=_as_int(mode_of([s.mcc for s in group])),
                mnc=_as_str(mode_of([s.mnc for s in group])),
                enb_id=_as_int(mode_of([s.enb_id for s in group])),
                ci=_as_int(mode_of([s.ci for s in group])),
                pci=_as_int(mode_of([s.pci for s in group])),
                tac=_as_int(mode_of([s.tac for s in group])),
                earfcn_dl=earfcn,
                earfcn_ul=earfcn_ul_from_dl(earfcn),
                band=_as_str(mode_of([s.band for s in group])),
                bandwidth=_as_float(mode_of([s.bandwidth for s in group])),
                rsrp=stats["rsrp"]["avg"],
                rsrq=stats["rsrq"]["avg"],
                sinr=stats["sinr"]["avg"],
                rssi=stats["rssi"]["avg"],
                ta=_as_int(mode_of([s.ta for s in group])),
                sample_count=len(group),
                raw_json=_raw_json(group, valid, meta, missing, stats),
            )
        )
    rows.sort(key=lambda row: (row.sample_time or "", row.pci is None))
    return rows, stats


def build_gnss(
    samples: Sequence[SampleMetrics],
    *,
    point_id: int,
) -> tuple[GnssSample | None, list[GnssSatellite]]:
    """采样序列 -> 一条定位 + 卫星列表；没有任何定位/卫星时返回 (None, [])。

    选「最后一个带定位的样本」而不是取平均：定位是瞬时值，跨点位平均没有意义；
    一次采集内如果中途丢星，保留最近一次有效定位并靠 age_s 说明新鲜度。
    """
    chosen: tuple[SampleMetrics, GnssFix] | None = None
    for sample in samples:
        fix = sample.gnss
        if fix is None or not fix.ok:
            continue
        if fix.has_fix and fix.age_s is not None and float(fix.age_s) > MAX_GNSS_AGE_S:
            # 坐标太旧：可能是上一个点位/上次外场留下的缓存，不能当成当前点位的定位
            continue
        if fix.has_fix or fix.satellite_count:
            chosen = (sample, fix)
    if chosen is None:
        return None, []

    sample, fix = chosen
    row = GnssSample(
        point_id=point_id,
        sample_time=sample.captured_at.strftime(TIME_FORMAT),
        provider=fix.provider,
        latitude=fix.latitude,
        longitude=fix.longitude,
        altitude=fix.altitude,
        accuracy_h=fix.accuracy_h,
        accuracy_v=fix.accuracy_v,
        speed=fix.speed,
        bearing=fix.bearing,
        satellite_count=fix.satellite_count,
        used_in_fix=fix.used_in_fix,
        max_cn0=fix.max_cn0,
        mean_cn0=fix.mean_cn0,
        fix_time=fix.fix_time,
        age_s=fix.age_s,
        source=fix.source,
        raw_json=json.dumps(fix.as_dict(), ensure_ascii=False),
    )
    satellites = [
        GnssSatellite(
            constellation=satellite.constellation,
            svid=satellite.svid,
            cn0=satellite.cn0,
            elevation=satellite.elevation,
            azimuth=satellite.azimuth,
            used_in_fix=1 if satellite.used_in_fix else 0,
            raw_json=None,
        )
        for satellite in fix.satellites
    ]
    return row, satellites


def _raw_json(
    group: Sequence[SampleMetrics],
    all_valid: Sequence[SampleMetrics],
    meta: dict[str, Any] | None,
    missing: Sequence[str],
    stats: dict[str, Any],
) -> str:
    """原始报文存档：series 供复核，missing 供界面标注"未采集"。"""
    source = "adb:dumpsys telephony.registry"
    if meta and (meta.get("apk") or {}).get("ready"):
        source += "+apk:getAllCellInfo"
    payload: dict[str, Any] = {
        "source": source,
        "missing": list(missing),
        "stats": stats,
        "series": [sample.as_series_row() for sample in all_valid],
        "neighbor_rsrp": [
            [neighbor.rsrp for neighbor in sample.neighbors] for sample in all_valid if sample.neighbors
        ],
    }
    if meta:
        payload["meta"] = meta
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def aggregate_neighbors(
    samples: Sequence[SampleMetrics],
    *,
    point_id: int,
    serving_earfcn: int | None = None,
) -> list[NeighborCell]:
    """邻区聚合：只在能拿到 PCI 的机型上产生行（t_lte_neighbor_cell.pci NOT NULL）。"""
    valid = [sample for sample in samples if sample.valid]
    if not valid:
        return []
    total = len(valid)
    buckets: dict[tuple[int, int | None], list[NeighborSample]] = {}
    for sample in valid:
        for neighbor in sample.neighbors:
            if neighbor.pci is None:
                continue
            buckets.setdefault((neighbor.pci, neighbor.earfcn), []).append(neighbor)
    if not buckets:
        return []

    order = serving_earfcn if serving_earfcn is not None else _as_int(
        mode_of([s.earfcn for s in valid])
    )
    scored: list[tuple[float, tuple[int, int | None], list[NeighborSample]]] = []
    for key, items in buckets.items():
        summary = summarize([item.rsrp for item in items])
        scored.append((summary.avg if summary.avg is not None else -999.0, key, items))
    scored.sort(key=lambda item: -item[0])

    rows: list[NeighborCell] = []
    for rank, (avg_rsrp, (pci, earfcn), items) in enumerate(scored, start=1):
        occurrence = len(items) / total
        is_same_freq = 1 if (earfcn is None or order is None or earfcn == order) else 0
        candidate = 1 if occurrence >= 0.5 and avg_rsrp >= -105.0 and rank <= 3 else 0
        rows.append(
            NeighborCell(
                point_id=point_id,
                sample_time=valid[-1].captured_at.strftime(TIME_FORMAT),
                pci=pci,
                earfcn=earfcn,
                band=band_from_earfcn(earfcn),
                rsrp=avg_rsrp if avg_rsrp > -999 else None,
                rsrq=summarize([item.rsrq for item in items]).avg,
                priority=min(rank, 7),
                is_same_freq=is_same_freq,
                is_handover_candidate=candidate,
                raw_json=json.dumps(
                    {"occurrence": round(occurrence, 3), "samples": len(items), "rank": rank},
                    ensure_ascii=False,
                ),
            )
        )
    return rows


def aggregate_point(
    samples: Sequence[SampleMetrics],
    *,
    point_id: int,
    meta: dict[str, Any] | None = None,
) -> tuple[list[ServingCell], list[NeighborCell], dict[str, Any]]:
    """一次采集的完整聚合入口（服务小区 + 邻区 + 统计）。"""
    serving_rows, stats = aggregate_serving(samples, point_id=point_id, meta=meta)
    earfcn = _as_int(mode_of([s.earfcn for s in samples if s.valid]))
    neighbor_rows = aggregate_neighbors(samples, point_id=point_id, serving_earfcn=earfcn)
    return serving_rows, neighbor_rows, stats


def _as_float(value: Any) -> float | None:
    try:
        return round(float(value), 2) if value is not None else None
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    return None if value is None else str(value)

