"""辅助 APK（getAllCellInfo）JSON 解析。

为什么需要它：Android 13+ 的 `CellIdentity.toString()` 把 PCI/CI/TAC 打成 `[****]`，
`dumpsys telephony.registry` 拿不到小区标识；而 `TelephonyManager.getAllCellInfo()`
在拿到定位权限时仍能返回真实的 PCI/CI/TAC/EARFCN。采集器因此配套一个极小的 APK
（`apk/` 目录，无需 root），把结果写成 JSON，由 adb 读回来。

JSON 结构（version 2；version 1 旧包没有 gnss 节点）：

    {"ok": true, "source": "apk", "version": 1, "ts": 1765113000123, "sdk": 37,
     "device": "vivo V2309A", "location_enabled": true,
     "subs": [
       {"sub_id": 1, "slot": 0, "carrier": "中国移动", "operator": "46000",
        "data_rat": "LTE", "voice_rat": "LTE", "data_reg_state": 0, "voice_reg_state": 0,
        "channel_number": 39148, "bandwidths_khz": [20000],
        "signal": {"rsrp": -91, "rsrq": -7, "rssi": -55, "sinr": 24, "level": 4, "ta": 12},
        "cells": [{"rat": "LTE", "registered": true, "pci": 42, "ci": 139814401,
                   "tac": 32160, "earfcn": 39148, "bands": [40], "bandwidth_khz": 20000,
                   "mcc": "460", "mnc": "00", "rsrp": -91, "rsrq": -7, "rssi": -55,
                   "sinr": 24, "level": 4, "ta": 12}]}]}

version 2 增加 GNSS 定位与卫星（旧版 APK 没有该节点，解析为 None）：

    {"version": 2,
     "gnss": {"ok": true, "provider": "gps", "lat": 30.123456, "lon": 120.123456,
              "alt": 12.3, "accuracy": 4.0, "accuracy_v": 8.0, "speed": 0.0, "bearing": 0.0,
              "time": "2026-12-08 14:44:11", "age_s": 2.1, "visible": 20, "used": 12,
              "max_cn0": 42, "mean_cn0": 32,
              "satellites": [{"constellation": "gps", "svid": 3, "cn0": 41,
                              "elevation": 45.0, "azimuth": 123.0, "used": true}]}}

解析原则与 registry 解析一致：越界 / 哑值一律 None，绝不写 0 冒充；
APK 不可用（未安装、未授权、定位关闭）时返回 `ok=False` 的 CellDump，调用方自行降级。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from collector.parsers.earfcn import (
    band_from_earfcn,
    band_label,
    bandwidth_from_khz,
    is_valid_lte_earfcn,
    nr_band_label,
)
from collector.parsers.text_utils import in_range, norm_plmn, to_float, to_int
from db.models import GNSS_CONSTELLATION

_RSRP_RANGE = (-160.0, -20.0)
_RSRQ_RANGE = (-30.0, 10.0)
_SINR_RANGE = (-30.0, 40.0)
_RSSI_RANGE = (-120.0, -20.0)


def _dbm(value: Any, low: float, high: float) -> float | None:
    number = to_float(value)
    if number is None or not in_range(number, low, high):
        return None
    return round(float(number), 2)


def _num(value: Any, low: int = 0, high: int = 10**12) -> int | None:
    number = to_int(value)
    if number is None or not low <= number <= high:
        return None
    return number


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"true", "yes", "1"}


_CN0_RANGE = (0.0, 60.0)
_ACCURACY_RANGE = (0.0, 10000.0)


@dataclass
class GnssSatelliteInfo:
    """APK 报上来的单颗 GNSS 卫星。"""

    constellation: str = "unknown"
    svid: int | None = None
    cn0: float | None = None
    elevation: float | None = None
    azimuth: float | None = None
    used_in_fix: bool = False

    @property
    def constellation_label(self) -> str:
        return GNSS_CONSTELLATION.get(self.constellation, self.constellation)

    def as_dict(self) -> dict[str, Any]:
        return {
            "constellation": self.constellation,
            "svid": self.svid,
            "cn0": self.cn0,
            "elevation": self.elevation,
            "azimuth": self.azimuth,
            "used": self.used_in_fix,
        }


@dataclass
class GnssFix:
    """一次定位结果 + 卫星列表（APK JSON 的 gnss 节点）。"""

    ok: bool = False
    provider: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    altitude: float | None = None
    accuracy_h: float | None = None
    accuracy_v: float | None = None
    speed: float | None = None
    bearing: float | None = None
    fix_time: str | None = None
    age_s: float | None = None
    satellite_count: int | None = None
    used_in_fix: int | None = None
    max_cn0: float | None = None
    mean_cn0: float | None = None
    source: str = "apk"
    error: str | None = None
    satellites: list[GnssSatelliteInfo] = field(default_factory=list)

    @property
    def has_fix(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    @property
    def coordinate_text(self) -> str:
        if not self.has_fix:
            return "—"
        return f"{float(self.latitude):.6f}, {float(self.longitude):.6f}"

    @property
    def altitude_text(self) -> str:
        return "—" if self.altitude is None else f"{float(self.altitude):g} m"

    @property
    def accuracy_text(self) -> str:
        return "—" if self.accuracy_h is None else f"{float(self.accuracy_h):g} m"

    @property
    def satellite_text(self) -> str:
        if self.used_in_fix is None or self.satellite_count is None:
            return "—"
        return f"{self.used_in_fix}/{self.satellite_count}"

    @property
    def cn0_text(self) -> str:
        if self.mean_cn0 is None and self.max_cn0 is None:
            return "—"
        mean = "—" if self.mean_cn0 is None else f"{float(self.mean_cn0):g}"
        best = "—" if self.max_cn0 is None else f"{float(self.max_cn0):g}"
        return f"{mean} / {best} dBHz"

    @property
    def age_text(self) -> str:
        if self.age_s is None:
            return "—"
        return f"{float(self.age_s):g} s"

    def constellation_counts(self) -> list[tuple[str, str, int]]:
        """[(英文码, 中文标签, 数量)]，按数量降序；没有卫星明细时为空。"""
        counts: dict[str, int] = {}
        for satellite in self.satellites:
            counts[satellite.constellation] = counts.get(satellite.constellation, 0) + 1
        return [
            (code, GNSS_CONSTELLATION.get(code, code), count)
            for code, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        ]

    def summary(self) -> str:
        """一行摘要（状态栏 / 日志 / raw_json.meta 用）。"""
        if not self.ok:
            return f"未采集（{self.error or '无定位数据'}）"
        if not self.has_fix:
            return f"无定位（可见卫星 {self.satellite_count if self.satellite_count is not None else '—'}）"
        parts = [self.coordinate_text, f"精度 {self.accuracy_text}"]
        if self.satellite_count is not None:
            parts.append(f"卫星 {self.satellite_text}")
        if self.mean_cn0 is not None:
            parts.append(f"平均 CN0 {float(self.mean_cn0):g} dBHz")
        return " · ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "provider": self.provider,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "altitude": self.altitude,
            "accuracy_h": self.accuracy_h,
            "accuracy_v": self.accuracy_v,
            "speed": self.speed,
            "bearing": self.bearing,
            "fix_time": self.fix_time,
            "age_s": self.age_s,
            "satellite_count": self.satellite_count,
            "used_in_fix": self.used_in_fix,
            "max_cn0": self.max_cn0,
            "mean_cn0": self.mean_cn0,
            "source": self.source,
            "error": self.error,
            "satellites": len(self.satellites),
        }



@dataclass
class CellDumpCell:
    """APK 报上来的一个小区（主小区或邻区）。"""

    rat: str = "LTE"
    registered: bool = False
    pci: int | None = None
    ci: int | None = None
    tac: int | None = None
    earfcn: int | None = None
    band: str | None = None
    bandwidth_mhz: float | None = None
    mcc: int | None = None
    mnc: str | None = None
    rsrp: float | None = None
    rsrq: float | None = None
    rssi: float | None = None
    sinr: float | None = None
    level: int | None = None
    ta: int | None = None
    nci: int | None = None
    nrarfcn: int | None = None

    @property
    def enb_id(self) -> int | None:
        return int(self.ci) >> 8 if self.ci is not None else None

    @property
    def masked(self) -> bool:
        return self.pci is None and self.ci is None

    @property
    def valid(self) -> bool:
        return self.rsrp is not None or self.rssi is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "rat": self.rat,
            "registered": self.registered,
            "pci": self.pci,
            "ci": self.ci,
            "tac": self.tac,
            "earfcn": self.earfcn,
            "band": self.band,
            "bandwidth_mhz": self.bandwidth_mhz,
            "rsrp": self.rsrp,
            "rsrq": self.rsrq,
            "sinr": self.sinr,
            "level": self.level,
        }


@dataclass
class SubscriptionDump:
    """一张 SIM 的 APK 快照。"""

    sub_id: int | None = None
    slot: int | None = None
    carrier: str | None = None
    operator_plmn: str | None = None
    data_rat: str = "UNKNOWN"
    voice_rat: str = "UNKNOWN"
    data_reg_state: int | None = None
    voice_reg_state: int | None = None
    channel_number: int | None = None
    bandwidths_khz: list[int] = field(default_factory=list)
    signal: dict[str, Any] = field(default_factory=dict)
    cells: list[CellDumpCell] = field(default_factory=list)

    @property
    def in_service(self) -> bool:
        states = {state for state in (self.data_reg_state, self.voice_reg_state) if state is not None}
        return 0 in states

    @property
    def serving_cell(self) -> CellDumpCell | None:
        for cell in self.cells:
            if cell.registered:
                return cell
        return None

    @property
    def neighbors(self) -> list[CellDumpCell]:
        return [cell for cell in self.cells if not cell.registered]

    @property
    def plmn(self) -> str | None:
        if self.operator_plmn:
            return self.operator_plmn.split(",")[0]
        cell = self.serving_cell
        if cell is not None and cell.mcc is not None and cell.mnc is not None:
            return f"{cell.mcc}{cell.mnc}"
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "sub_id": self.sub_id,
            "slot": self.slot,
            "carrier": self.carrier,
            "plmn": self.plmn,
            "data_rat": self.data_rat,
            "in_service": self.in_service,
            "cells": len(self.cells),
            "serving_pci": (self.serving_cell.pci if self.serving_cell else None),
        }


@dataclass
class CellDump:
    """一次 APK dump 的解析结果。"""

    captured_at: datetime
    ok: bool = True
    source: str = "apk"
    version: int = 1
    sdk: int | None = None
    device: str | None = None
    location_enabled: bool | None = None
    raw_ts: int | None = None
    subs: list[SubscriptionDump] = field(default_factory=list)
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    gnss: GnssFix | None = None

    # ------------------------------------------------------------------
    def serving_sub(self) -> SubscriptionDump | None:
        """选主卡：优先 LTE 在服且有主小区，其次信号最好的在服卡。"""
        pool = [sub for sub in self.subs if sub.in_service and sub.serving_cell is not None]
        pool = pool or [sub for sub in self.subs if sub.serving_cell is not None] or list(self.subs)
        if not pool:
            return None
        lte = [sub for sub in pool if sub.data_rat.upper() == "LTE" or sub.voice_rat.upper() == "LTE"]
        chosen = lte or pool

        def score(sub: SubscriptionDump) -> tuple[int, int, float]:
            cell = sub.serving_cell
            rsrp = cell.rsrp if cell is not None and cell.rsrp is not None else -999.0
            return (0 if sub.in_service else 1, 0 if cell is not None else 1, -rsrp)

        chosen.sort(key=score)
        return chosen[0]

    def serving_cell(self) -> CellDumpCell | None:
        sub = self.serving_sub()
        return sub.serving_cell if sub is not None else None

    def neighbors(self) -> list[CellDumpCell]:
        """主卡的邻区（只要带 PCI 的，邻区表要求 pci 非空）。"""
        sub = self.serving_sub()
        if sub is None:
            return []
        return [cell for cell in sub.neighbors if cell.pci is not None]

    @property
    def has_identity(self) -> bool:
        cell = self.serving_cell()
        return cell is not None and not cell.masked

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "source": self.source,
            "version": self.version,
            "sdk": self.sdk,
            "device": self.device,
            "location_enabled": self.location_enabled,
            "error": self.error,
            "captured_at": self.captured_at.strftime("%Y-%m-%d %H:%M:%S"),
            "subs": [sub.as_dict() for sub in self.subs],
            "gnss": self.gnss.as_dict() if self.gnss is not None else None,
        }


# ----------------------------------------------------------------------
# 解析
# ----------------------------------------------------------------------
def _parse_cell(raw: Mapping[str, Any]) -> CellDumpCell:
    earfcn = _num(raw.get("earfcn"), 0, 262143)
    if earfcn is None:
        earfcn = _num(raw.get("channel_number"), 0, 262143)
    nrarfcn = _num(raw.get("nrarfcn"), 0, 3279165)
    bands = raw.get("bands")
    band: str | None = None
    if isinstance(bands, (list, tuple)) and bands:
        band = band_label(bands[0])
    if band is None:
        band = band_from_earfcn(earfcn) or nr_band_label(nrarfcn)
    mcc_int: int | None = None
    mnc_str: str | None = None
    mcc, mnc = raw.get("mcc"), raw.get("mnc")
    if mcc is not None and mnc is not None:
        digits = f"{str(mcc).strip()}{str(mnc).strip()}"
        if digits.isdigit() and len(digits) in (5, 6):
            mcc_int, mnc_str = norm_plmn(digits)
    return CellDumpCell(
        rat=str(raw.get("rat") or "LTE").upper(),
        registered=_flag(raw.get("registered")),
        pci=_num(raw.get("pci"), 0, 1007),
        ci=_num(raw.get("ci"), 0, 2**36),
        tac=_num(raw.get("tac"), 0, 65535),
        earfcn=earfcn if is_valid_lte_earfcn(earfcn) else None,
        band=band,
        bandwidth_mhz=bandwidth_from_khz(raw.get("bandwidth_khz") or raw.get("bandwidth")),
        mcc=mcc_int,
        mnc=mnc_str,
        rsrp=_dbm(raw.get("rsrp"), *_RSRP_RANGE),
        rsrq=_dbm(raw.get("rsrq"), *_RSRQ_RANGE),
        rssi=_dbm(raw.get("rssi"), *_RSSI_RANGE),
        sinr=_dbm(raw.get("sinr"), *_SINR_RANGE),
        level=_num(raw.get("level"), 0, 4),
        ta=_num(raw.get("ta"), 0, 1283),
        nci=_num(raw.get("nci"), 0, 2**36),
        nrarfcn=nrarfcn,
    )


def _parse_sub(raw: Mapping[str, Any]) -> SubscriptionDump:
    cells_raw = raw.get("cells")
    cells = (
        [_parse_cell(item) for item in cells_raw if isinstance(item, Mapping)]
        if isinstance(cells_raw, list)
        else []
    )
    signal_raw = raw.get("signal")
    signal: dict[str, Any] = {}
    if isinstance(signal_raw, Mapping):
        signal = {
            "rsrp": _dbm(signal_raw.get("rsrp"), *_RSRP_RANGE),
            "rsrq": _dbm(signal_raw.get("rsrq"), *_RSRQ_RANGE),
            "rssi": _dbm(signal_raw.get("rssi"), *_RSSI_RANGE),
            "sinr": _dbm(signal_raw.get("sinr"), *_SINR_RANGE),
            "level": _num(signal_raw.get("level"), 0, 4),
            "ta": _num(signal_raw.get("ta"), 0, 1283),
        }
    bandwidths: list[int] = []
    for item in raw.get("bandwidths_khz") or []:
        number = _num(item, 0, 100000)
        if number:
            bandwidths.append(number)
    operator = raw.get("operator")
    return SubscriptionDump(
        sub_id=_num(raw.get("sub_id"), 0, 10**6),
        slot=_num(raw.get("slot"), 0, 8),
        carrier=(str(raw.get("carrier")) if raw.get("carrier") else None),
        operator_plmn=(str(operator).strip() if operator else None),
        data_rat=str(raw.get("data_rat") or "UNKNOWN").upper(),
        voice_rat=str(raw.get("voice_rat") or "UNKNOWN").upper(),
        data_reg_state=_num(raw.get("data_reg_state"), 0, 4),
        voice_reg_state=_num(raw.get("voice_reg_state"), 0, 4),
        channel_number=_num(raw.get("channel_number"), 0, 262143),
        bandwidths_khz=bandwidths,
        signal=signal,
        cells=cells,
    )


def _optional_float(value: Any, low: float, high: float) -> float | None:
    number = to_float(value)
    if number is None or not in_range(number, low, high):
        return None
    return round(float(number), 6)


def _norm_constellation(value: Any) -> str:
    text = str(value or "").strip().lower()
    aliases = {
        "gps": "gps",
        "glonass": "glonass",
        "beidou": "beidou",
        "bds": "beidou",
        "galileo": "galileo",
        "qzss": "qzss",
        "sbas": "sbas",
        "irnss": "irnss",
        "navic": "irnss",
    }
    return aliases.get(text, "unknown")


def parse_gnss(raw: Mapping[str, Any] | None, warnings: list[str] | None = None) -> GnssFix | None:
    """解析 APK JSON 的 ``gnss`` 节点；没有该节点（version 1 旧包）时返回 None。"""
    if not isinstance(raw, Mapping):
        return None
    notes = warnings if warnings is not None else []
    ok = _flag(raw.get("ok", True))
    fix = GnssFix(ok=ok, source=str(raw.get("source") or "apk"))
    if not ok:
        fix.error = str(raw.get("error") or "定位未就绪")
        return fix

    latitude = _optional_float(raw.get("lat", raw.get("latitude")), -90.0, 90.0)
    longitude = _optional_float(raw.get("lon", raw.get("longitude")), -180.0, 180.0)
    if (
        latitude is not None
        and longitude is not None
        and abs(latitude) < 1e-7
        and abs(longitude) < 1e-7
    ):
        # (0,0) 是未定位时的常见哑值，不能当成几内亚湾坐标入库
        notes.append("APK 返回 (0,0) 定位，已按未定位处理")
        latitude = longitude = None
    fix.latitude = latitude
    fix.longitude = longitude
    fix.provider = str(raw.get("provider")) if raw.get("provider") else None
    fix.altitude = _optional_float(raw.get("alt", raw.get("altitude")), -1000.0, 20000.0)
    fix.accuracy_h = _optional_float(raw.get("accuracy", raw.get("accuracy_h")), *_ACCURACY_RANGE)
    fix.accuracy_v = _optional_float(raw.get("accuracy_v"), *_ACCURACY_RANGE)
    fix.speed = _optional_float(raw.get("speed"), 0.0, 500.0)
    fix.bearing = _optional_float(raw.get("bearing"), 0.0, 360.0)
    fix.age_s = _optional_float(raw.get("age_s", raw.get("age")), 0.0, 86400.0)
    timestamp = raw.get("time", raw.get("fix_time"))
    fix.fix_time = str(timestamp).strip() if timestamp else None

    satellites_raw = raw.get("satellites")
    if isinstance(satellites_raw, list):
        for item in satellites_raw:
            if not isinstance(item, Mapping):
                continue
            satellite = GnssSatelliteInfo(
                constellation=_norm_constellation(item.get("constellation")),
                svid=_num(item.get("svid"), 0, 999),
                cn0=_optional_float(item.get("cn0"), *_CN0_RANGE),
                elevation=_optional_float(item.get("elevation"), -90.0, 90.0),
                azimuth=_optional_float(item.get("azimuth"), 0.0, 360.0),
                used_in_fix=_flag(item.get("used", item.get("used_in_fix", False))),
            )
            if satellite.svid is None and satellite.cn0 is None:
                continue
            fix.satellites.append(satellite)

    visible = _num(raw.get("visible", raw.get("satellite_count")), 0, 200)
    used = _num(raw.get("used", raw.get("used_in_fix")), 0, 200)
    if not visible and fix.satellites:
        visible = len(fix.satellites)
    if used is None and fix.satellites:
        used = sum(1 for satellite in fix.satellites if satellite.used_in_fix)
    fix.satellite_count = visible
    fix.used_in_fix = used

    cn0_values = [satellite.cn0 for satellite in fix.satellites if satellite.cn0 is not None]
    max_cn0 = _optional_float(raw.get("max_cn0"), *_CN0_RANGE)
    mean_cn0 = _optional_float(raw.get("mean_cn0"), *_CN0_RANGE)
    if max_cn0 is None and cn0_values:
        max_cn0 = round(max(cn0_values), 1)
    if mean_cn0 is None and cn0_values:
        mean_cn0 = round(sum(cn0_values) / len(cn0_values), 1)
    fix.max_cn0 = max_cn0
    fix.mean_cn0 = mean_cn0
    return fix


def _load_mapping(text: str) -> Mapping[str, Any] | None:
    """容错读取：允许 adb 输出带提示行，取最外层一对花括号。"""
    stripped = text.strip().lstrip("\ufeff")
    if not stripped:
        return None
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(stripped[start : end + 1])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, Mapping) else None


def parse_cell_dump(
    text: str | Mapping[str, Any] | None,
    captured_at: datetime | None = None,
) -> CellDump | None:
    """APK JSON -> CellDump；完全没有 JSON 内容时返回 None（没读到，不是权限问题）。"""
    moment = captured_at or datetime.now()
    if text is None:
        return None
    payload = text if isinstance(text, Mapping) else _load_mapping(text)
    if payload is None:
        return None
    ok = _flag(payload.get("ok", False))
    warnings: list[str] = []
    location_enabled = payload.get("location_enabled")
    if location_enabled is not None and not _flag(location_enabled):
        warnings.append("手机定位服务未开启（getAllCellInfo 需要定位权限 + 定位开关）")
    subs_raw = payload.get("subs")
    subs = (
        [_parse_sub(item) for item in subs_raw if isinstance(item, Mapping)]
        if isinstance(subs_raw, list)
        else []
    )
    gnss = parse_gnss(payload.get("gnss"), warnings)
    dump = CellDump(
        captured_at=moment,
        ok=ok,
        source=str(payload.get("source") or "apk"),
        version=_num(payload.get("version"), 0, 99) or 1,
        sdk=_num(payload.get("sdk"), 0, 999),
        device=(str(payload.get("device")) if payload.get("device") else None),
        location_enabled=None if location_enabled is None else _flag(location_enabled),
        raw_ts=_num(payload.get("ts"), 0, 10**15),
        subs=subs,
        error=(str(payload.get("error")) if payload.get("error") else None),
        warnings=warnings,
        gnss=gnss,
    )
    if not ok and dump.error is None:
        dump.error = "APK 返回 ok=false（未授权或定位关闭）"
    if ok and not subs:
        dump.ok = False
        dump.error = "APK 未返回任何 SIM 数据（请检查 SIM 卡与权限）"
    return dump


