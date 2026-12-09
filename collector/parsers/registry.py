"""dumpsys telephony.registry 解析（核心数据源）。

真实文本结构（vivo V2309A / Android 17 实测）：

    last known state:
      Phone Id=0
        mCallState=0
        mServiceState={mVoiceRegState=0(IN_SERVICE), mDataRegState=0(IN_SERVICE), ...}
        mSignalStrength=SignalStrength:{..., mLte=CellSignalStrengthLte: rssi=-77 rsrp=-85 ...}
        mCellIdentity=CellIdentityLte:{ mCi=[****] mPci=[****] ... mBands=[40] ...}
        mCellInfo=[CellInfoLte:{mRegistered=YES ...}, CellInfoLte:{mRegistered=NO ...}]
        ...
      Phone Id=1
        ...
    local logs:
      2026-12-07T12:17:59.854654 - notifyDisplayInfoChanged: ...

解析原则：只认 key=value 与已知子结构，遇到新字段直接忽略；
打码值（[****]）与哑值（2147483647）一律 None，绝不写 0 冒充。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from collector.parsers.earfcn import (
    band_from_earfcn,
    band_label,
    bandwidth_from_khz,
)
from collector.parsers.text_utils import (
    find_block,
    find_int,
    find_value,
    in_range,
    parse_int_list,
    slice_braces,
    to_int,
)

SERVICE_STATES = frozenset({"IN_SERVICE", "HOME", "ROAMING"})
CALL_STATE_IDLE = 0
CALL_STATE_RINGING = 1
CALL_STATE_OFFHOOK = 2

_RSRP_RANGE = (-160.0, -20.0)
_RSRQ_RANGE = (-30.0, 10.0)
_SINR_RANGE = (-30.0, 40.0)
_RSSI_RANGE = (-120.0, -20.0)


@dataclass
class CellIdentityInfo:
    """小区标识（打码机型上 pci/ci/tac/earfcn 全为 None）。"""

    rat: str = "LTE"
    pci: int | None = None
    ci: int | None = None
    tac: int | None = None
    earfcn: int | None = None
    band: str | None = None
    bandwidth_mhz: float | None = None
    mcc: int | None = None
    mnc: str | None = None
    nci: int | None = None

    @property
    def enb_id(self) -> int | None:
        """eNB ID = CI >> 8（28bit CI 的高 20 位）。"""
        return int(self.ci) >> 8 if self.ci is not None else None

    @property
    def masked(self) -> bool:
        return self.pci is None and self.ci is None

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["enb_id"] = self.enb_id
        data["masked"] = self.masked
        return data


@dataclass
class SignalInfo:
    """各制式信号；LTE 之外只留 NR 的 ss-rsrp/ss-sinr 备用。"""

    rsrp: float | None = None
    rsrq: float | None = None
    sinr: float | None = None
    rssi: float | None = None
    level: int | None = None
    ta: int | None = None
    cqi: int | None = None
    nr_rsrp: float | None = None
    nr_sinr: float | None = None
    source: str = "registry"

    @property
    def valid(self) -> bool:
        return self.rsrp is not None or self.rssi is not None

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("source", None)
        return data


@dataclass
class RegistrationInfo:
    """mNetworkRegistrationInfos 的一项。"""

    domain: str = ""
    transport: str = ""
    state: str = ""
    rat: str = ""
    plmn: str | None = None
    reject_cause: int | None = None
    identity: CellIdentityInfo | None = None


@dataclass
class ServiceStateInfo:
    voice_reg_state: str = "UNKNOWN"
    data_reg_state: str = "UNKNOWN"
    voice_rat: str = "UNKNOWN"
    data_rat: str = "UNKNOWN"
    channel_number: int | None = None
    bandwidth_khz: list[int] = field(default_factory=list)
    bands: list[int] = field(default_factory=list)
    operator_alpha_long: str = ""
    operator_alpha_short: str = ""
    operator_plmn: str | None = None
    roaming: bool = False
    nr_state: str | None = None
    emergency_only: bool = False
    registrations: list[RegistrationInfo] = field(default_factory=list)

    def registration(self, domain: str = "PS", transport: str = "WWAN") -> RegistrationInfo | None:
        for item in self.registrations:
            if item.domain == domain and item.transport == transport:
                return item
        return None

    @property
    def in_service(self) -> bool:
        return self.data_reg_state in SERVICE_STATES or self.voice_reg_state in SERVICE_STATES

    @property
    def lte_earfcn(self) -> int | None:
        """只有 LTE 服务态下的 mChannelNumber 才是合法 EARFCN。"""
        if self.data_rat != "LTE" and self.voice_rat != "LTE":
            return None
        if self.channel_number is None or not 0 <= self.channel_number <= 262143:
            return None
        return self.channel_number

    @property
    def bandwidth_mhz(self) -> float | None:
        for khz in self.bandwidth_khz:
            value = bandwidth_from_khz(khz)
            if value:
                return value
        return None

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["in_service"] = self.in_service
        data["lte_earfcn"] = self.lte_earfcn
        return data

@dataclass
class CallInfo:
    """通话状态：掉话判定靠 call_state + disconnect cause 组合。"""

    call_state: int | None = None
    precise_state: str = ""
    disconnect_cause: int | None = None
    ims_disconnect_reason: str | None = None
    data_connection_state: int | None = None
    data_activity: int | None = None

    @property
    def in_call(self) -> bool:
        return self.call_state in (CALL_STATE_RINGING, CALL_STATE_OFFHOOK)

    @property
    def idle(self) -> bool:
        return self.call_state == CALL_STATE_IDLE

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["in_call"] = self.in_call
        return data


@dataclass
class CellMeasurement:
    """mCellInfo 中的一条：主小区 mRegistered=YES，邻区 mRegistered=NO。"""

    registered: bool = False
    rat: str = "LTE"
    identity: CellIdentityInfo | None = None
    signal: SignalInfo = field(default_factory=SignalInfo)
    timestamp_ns: int | None = None
    connection_status: int | None = None

    @property
    def is_neighbor(self) -> bool:
        return not self.registered

    def as_dict(self) -> dict[str, Any]:
        return {
            "registered": self.registered,
            "rat": self.rat,
            "identity": self.identity.as_dict() if self.identity else None,
            "signal": self.signal.as_dict(),
            "connection_status": self.connection_status,
        }


@dataclass
class PhoneSnapshot:
    """一个 Phone Id 的完整状态（双卡时有两份）。"""

    phone_id: int = 0
    service: ServiceStateInfo = field(default_factory=ServiceStateInfo)
    signal: SignalInfo = field(default_factory=SignalInfo)
    identity: CellIdentityInfo | None = None
    cells: list[CellMeasurement] = field(default_factory=list)
    call: CallInfo = field(default_factory=CallInfo)
    radio_power: int | None = None
    display_network: str | None = None
    allowed_network_type: int | None = None

    # ------------------------------------------------------------------
    @property
    def serving_cell(self) -> CellMeasurement | None:
        for cell in self.cells:
            if cell.registered:
                return cell
        return None

    @property
    def neighbor_cells(self) -> list[CellMeasurement]:
        return [cell for cell in self.cells if cell.is_neighbor]

    @property
    def best_identity(self) -> CellIdentityInfo | None:
        """主小区标识：mCellIdentity > PS 注册信息 > mCellInfo 主小区。"""
        if self.identity is not None and not self.identity.masked:
            return self.identity
        registration = self.service.registration()
        if registration is not None and registration.identity is not None and not registration.identity.masked:
            return registration.identity
        serving = self.serving_cell
        if serving is not None and serving.identity is not None and not serving.identity.masked:
            return serving.identity
        return self.identity or (registration.identity if registration else None)

    @property
    def earfcn(self) -> int | None:
        identity = self.best_identity
        if identity is not None and identity.earfcn is not None:
            return identity.earfcn
        return self.service.lte_earfcn

    @property
    def band(self) -> str | None:
        identity = self.best_identity
        if identity is not None and identity.band:
            return identity.band
        if self.service.bands:
            return band_label(self.service.bands[0])
        return band_from_earfcn(self.earfcn)

    @property
    def lte_in_service(self) -> bool:
        return self.service.in_service and (
            self.service.data_rat == "LTE"
            or self.service.voice_rat == "LTE"
            or (self.best_identity is not None and self.best_identity.rat == "LTE")
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "phone_id": self.phone_id,
            "service": self.service.as_dict(),
            "signal": self.signal.as_dict(),
            "identity": self.best_identity.as_dict() if self.best_identity else None,
            "cells": [cell.as_dict() for cell in self.cells],
            "call": self.call.as_dict(),
            "radio_power": self.radio_power,
            "display_network": self.display_network,
        }


@dataclass
class HistoryEvent:
    """local logs 里的一条通知记录（带设备时间戳）。"""

    timestamp: datetime | None
    timestamp_text: str
    name: str
    payload: str = ""


@dataclass
class RegistrySnapshot:
    """一次 dumpsys telephony.registry 的解析结果。"""

    captured_at: datetime
    phones: list[PhoneSnapshot] = field(default_factory=list)
    history: list[HistoryEvent] = field(default_factory=list)
    active_data_sub_id: int | None = None
    default_sub_id: int | None = None
    default_phone_id: int | None = None
    raw_chars: int = 0

    def serving_phone(self) -> PhoneSnapshot | None:
        """选主卡：优先 LTE 在服、其次任何在服、最后任意有信号的一张。"""
        lte = [p for p in self.phones if p.lte_in_service]
        pool = lte or [p for p in self.phones if p.service.in_service] or list(self.phones)
        if not pool:
            return None
        pool.sort(key=lambda p: (not p.signal.valid, p.phone_id))
        return pool[0]

    def phone(self, phone_id: int) -> PhoneSnapshot | None:
        for item in self.phones:
            if item.phone_id == phone_id:
                return item
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "captured_at": self.captured_at.isoformat(timespec="seconds"),
            "active_data_sub_id": self.active_data_sub_id,
            "default_sub_id": self.default_sub_id,
            "default_phone_id": self.default_phone_id,
            "phones": [p.as_dict() for p in self.phones],
            "history": [
                {"time": ev.timestamp_text, "name": ev.name, "payload": ev.payload[:200]}
                for ev in self.history[-30:]
            ],
        }


# ---------------------------------------------------------------------------
# 顶层入口
# ---------------------------------------------------------------------------
_PHONE_HEADER = re.compile(r"^\s{2}Phone Id=(\d+)\s*$", re.MULTILINE)
_STATE_FIELD = re.compile(r"^\s{4}([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_HISTORY_LINE = re.compile(
    r"^\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+-\s+([A-Za-z0-9_]+):\s*(.*)$"
)


def parse_registry(text: str, captured_at: datetime | None = None) -> RegistrySnapshot:
    """解析整份 dumpsys telephony.registry 输出。"""
    clean = (text or "").replace("\ufeff", "")
    logs_index = clean.find("local logs:")
    state_text = clean[:logs_index] if logs_index >= 0 else clean
    history_text = clean[logs_index:] if logs_index >= 0 else ""

    headers = list(_PHONE_HEADER.finditer(state_text))
    phones: list[PhoneSnapshot] = []
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(state_text)
        phones.append(_parse_phone_block(int(header.group(1)), state_text[header.end() : end]))

    return RegistrySnapshot(
        captured_at=captured_at or datetime.now(),
        phones=phones,
        history=parse_history(history_text),
        active_data_sub_id=find_int(r"(?m)^\s{2}mActiveDataSubId=(-?\d+)\s*$", state_text),
        default_sub_id=find_int(r"(?m)^\s{2}mDefaultSubId=(-?\d+)\s*$", state_text),
        default_phone_id=find_int(r"(?m)^\s{2}mDefaultPhoneId=(-?\d+)\s*$", state_text),
        raw_chars=len(text or ""),
    )


def _parse_phone_block(phone_id: int, block: str) -> PhoneSnapshot:
    fields: dict[str, str] = {}
    for line in block.splitlines():
        match = _STATE_FIELD.match(line)
        if match is not None:
            fields[match.group(1)] = match.group(2)

    phone = PhoneSnapshot(
        phone_id=phone_id,
        service=parse_service_state(fields.get("mServiceState", "")),
        signal=parse_signal_strength(fields.get("mSignalStrength", "")),
        identity=parse_cell_identity(fields.get("mCellIdentity", "")),
        cells=parse_cell_info(fields.get("mCellInfo", "")),
        call=CallInfo(
            call_state=to_int(fields.get("mCallState")),
            precise_state=fields.get("mPreciseCallState", ""),
            disconnect_cause=to_int(fields.get("mCallDisconnectCause"), -1),
            ims_disconnect_reason=fields.get("mImsCallDisconnectCause"),
            data_connection_state=to_int(fields.get("mDataConnectionState")),
            data_activity=to_int(fields.get("mDataActivity")),
        ),
        radio_power=to_int(fields.get("mRadioPowerState")),
        display_network=_display_network(fields),
        allowed_network_type=to_int(fields.get("mAllowedNetworkTypeValue")),
    )

    serving = phone.serving_cell
    if not phone.signal.valid and serving is not None:
        phone.signal = serving.signal
    if phone.identity is None and serving is not None:
        phone.identity = serving.identity
    return phone


def _display_network(fields: dict[str, str]) -> str | None:
    """TelephonyDisplayInfo 里的 network 字段（NSA 时会显示 NR_NSA）。"""
    for key in ("mVivoTelephonyDisplayInfo", "mTelephonyDisplayInfo"):
        value = find_value(r"network=([A-Za-z_0-9]+)", fields.get(key, ""))
        if value:
            return value
    return None


# ---------------------------------------------------------------------------
# ServiceState
# ---------------------------------------------------------------------------
def parse_service_state(text: str) -> ServiceStateInfo:
    if not text:
        return ServiceStateInfo()
    voice = re.search(r"mVoiceRegState=(\d+)\(([A-Z_0-9]+)\)", text)
    data = re.search(r"mDataRegState=(\d+)\(([A-Z_0-9]+)\)", text)
    info = ServiceStateInfo(
        voice_reg_state=voice.group(2) if voice else "UNKNOWN",
        data_reg_state=data.group(2) if data else "UNKNOWN",
        voice_rat=find_value(r"getRilVoiceRadioTechnology=\d+\(([A-Z_0-9]+)\)", text) or "UNKNOWN",
        data_rat=find_value(r"getRilDataRadioTechnology=\d+\(([A-Z_0-9]+)\)", text) or "UNKNOWN",
        channel_number=find_int(r"mChannelNumber=(-?\d+)", text),
        bandwidth_khz=parse_int_list(find_value(r"mCellBandwidths=\[([^\]]*)\]", text)),
        bands=parse_int_list(find_value(r"mBands=\[([^\]]*)\]", text)),
        operator_alpha_long=_clean_text(find_value(r"mOperatorAlphaLong=([^,}]*)", text)),
        operator_alpha_short=_clean_text(find_value(r"mOperatorAlphaShort=([^,}]*)", text)),
        operator_plmn=find_value(r"rRplmn=([0-9]{5,6})", text),
        roaming="roamingType=ROAMING" in text,
        emergency_only="mIsEmergencyOnly=true" in text,
        registrations=parse_registrations(text),
    )
    nr_state = find_value(r"nrState=([A-Za-z_]+)", text)
    info.nr_state = nr_state if nr_state and nr_state.upper() != "NULL" else None
    return info


def parse_registrations(text: str) -> list[RegistrationInfo]:
    """拆 mNetworkRegistrationInfos 的每一项（含嵌套 cellIdentity）。"""
    results: list[RegistrationInfo] = []
    pattern = re.compile(
        r"NetworkRegistrationInfo\{\s*domain=(\w+)\s+transportType=(\w+)\s+"
        r"registrationState=(\w+)\s+networkRegistrationState=(\w+)\s+"
        r"roamingType=(\w+)\s+accessNetworkTechnology=(\w+)\s+rejectCause=(\d+)"
    )
    matches = list(pattern.finditer(text))
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        segment = text[start:end]
        identity = None
        for marker in ("cellIdentity=CellIdentityLte:{", "cellIdentity=CellIdentityNr:{"):
            position = segment.find(marker)
            if position < 0:
                continue
            brace = segment.find("{", position)
            inner, _ = slice_braces(segment, brace)
            identity = parse_cell_identity(segment[position:brace] + "{" + inner + "}")
            break
        results.append(
            RegistrationInfo(
                domain=match.group(1),
                transport=match.group(2),
                state=match.group(4),
                rat=match.group(6),
                plmn=find_value(r"rRplmn=([0-9]{5,6})", segment),
                reject_cause=to_int(match.group(7)),
                identity=identity,
            )
        )
    return results


def _clean_text(value: str | None) -> str:
    if not value:
        return ""
    text = value.strip()
    return "" if text.lower() in {"null", "****"} else text


# ---------------------------------------------------------------------------
# 字段级工具
# ---------------------------------------------------------------------------
def _token(text: str, name: str) -> str | None:
    """取 `name=value` 的 value，支持 `[****]` 与 `mPci = [1]` 两种写法。"""
    pattern = r"(?<![A-Za-z0-9_])" + re.escape(name) + r"\s*=\s*(\[[^\]]*\]|[^,}\s]+)"
    match = re.search(pattern, text)
    return match.group(1) if match else None


def _int_token(text: str, name: str) -> int | None:
    value = _token(text, name)
    if value is None:
        return None
    return to_int(value.strip("[]").strip())


def _ranged(value: int | None, bounds: tuple[float, float]) -> float | None:
    if value is None or not in_range(value, *bounds):
        return None
    return float(value)


def _slice_after(text: str, marker: str) -> str | None:
    start = text.find(marker)
    if start < 0:
        return None
    body = text[start + len(marker) :]
    for stop in (",mNr=", "},primary="):
        index = body.find(stop)
        if index >= 0:
            body = body[:index]
    return body


def parse_cell_identity(text: str) -> CellIdentityInfo | None:
    """解析 CellIdentityLte / CellIdentityNr；打码字段一律 None。"""
    raw = (text or "").strip()
    if not raw or raw.lower() == "null" or raw == "[]":
        return None
    rat = "NR" if "CellIdentityNr" in raw else "LTE"
    bands = parse_int_list(_token(raw, "mBands") or "")
    earfcn = _int_token(raw, "mEarfcn") if rat == "LTE" else _int_token(raw, "mNrArfcn")
    mnc_text = _token(raw, "mMnc")
    mnc: str | None = None
    if mnc_text:
        digits = re.sub(r"\D", "", mnc_text)
        if digits:
            mnc = digits.zfill(2)
    info = CellIdentityInfo(
        rat=rat,
        pci=_int_token(raw, "mPci"),
        ci=_int_token(raw, "mCi"),
        tac=_int_token(raw, "mTac"),
        earfcn=earfcn if rat == "LTE" else None,
        band=band_label(bands[0]) if bands else band_from_earfcn(earfcn if rat == "LTE" else None),
        bandwidth_mhz=bandwidth_from_khz(_int_token(raw, "mBandwidth")),
        mcc=_int_token(raw, "mMcc"),
        mnc=mnc,
        nci=_int_token(raw, "mNci") if rat == "NR" else None,
    )
    if info.pci is None and info.ci is None and info.band is None and info.mcc is None:
        return None
    return info


def parse_signal_strength(text: str) -> SignalInfo:
    """mLte 段优先；缺失时由调用方回退 mCellInfo 主小区电平。"""
    if not text:
        return SignalInfo()
    lte = _slice_after(text, "mLte=CellSignalStrengthLte:")
    if lte is None:
        lte = _slice_after(text, "CellSignalStrengthLte:")
    signal = SignalInfo(source="registry")
    if lte is not None:
        ta = _int_token(lte, "ta")
        signal = SignalInfo(
            rsrp=_ranged(_int_token(lte, "rsrp"), _RSRP_RANGE),
            rsrq=_ranged(_int_token(lte, "rsrq"), _RSRQ_RANGE),
            sinr=_ranged(_int_token(lte, "rssnr"), _SINR_RANGE),
            rssi=_ranged(_int_token(lte, "rssi"), _RSSI_RANGE),
            level=_int_token(lte, "level"),
            ta=ta if ta is not None and 0 <= ta <= 1282 else None,
            cqi=_int_token(lte, "cqi"),
            source="registry",
        )
        if signal.cqi == 0:
            signal.cqi = None
        if signal.level is not None and not 0 <= signal.level <= 4:
            signal.level = None
    nr_block = find_block(text, "mNr=CellSignalStrengthNr")
    if nr_block:
        signal.nr_rsrp = _ranged(_int_token(nr_block, "ssRsrp"), _RSRP_RANGE)
        signal.nr_sinr = _ranged(_int_token(nr_block, "ssSinr"), _SINR_RANGE)
    return signal




# ---------------------------------------------------------------------------
# mCellInfo（主小区 + 邻区电平）
# ---------------------------------------------------------------------------
def parse_cell_info(text: str) -> list[CellMeasurement]:
    """解析 mCellInfo=[CellInfoLte:{...}, CellInfoLte:{...}]。"""
    cells: list[CellMeasurement] = []
    raw = (text or "").strip()
    if not raw or raw in {"[]", "null"}:
        return cells
    for match in re.finditer(r"CellInfo(Lte|Nr):\{", raw):
        brace = match.end() - 1
        try:
            inner, _ = slice_braces(raw, brace)
        except ValueError:
            continue
        if not inner.strip():
            continue
        cells.append(
            CellMeasurement(
                registered="mRegistered=YES" in inner,
                rat=match.group(1).upper(),
                identity=parse_cell_identity(inner),
                signal=parse_signal_strength(inner),
                timestamp_ns=find_int(r"mTimeStamp=(\d+)ns", inner),
                connection_status=find_int(r"mCellConnectionStatus=(\d+)", inner),
            )
        )
    return cells


# ---------------------------------------------------------------------------
# local logs（事件来源）
# ---------------------------------------------------------------------------
def parse_history(text: str) -> list[HistoryEvent]:
    events: list[HistoryEvent] = []
    for line in (text or "").splitlines():
        match = _HISTORY_LINE.match(line)
        if match is None:
            continue
        events.append(
            HistoryEvent(
                timestamp=_parse_iso(match.group(1)),
                timestamp_text=match.group(1),
                name=match.group(2),
                payload=match.group(3).strip(),
            )
        )
    return events


def _parse_iso(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
