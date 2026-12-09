"""getprop 输出解析 + 多卡属性取值规则。

格式固定为 `[key]: [value]`，双卡属性用逗号分隔（'LTE,LTE'），空值为 `[]`。
"""

from __future__ import annotations

import re

_PROP_LINE = re.compile(r"^\[([^\]]+)\]:\s*\[(.*)\]\s*$")

# gsm.network.type 的取值 -> 展示用的制式
NETWORK_TYPE_LABELS: dict[str, str] = {
    "LTE": "4G",
    "LTE_CA": "4G+",
    "NR": "5G",
    "NR_NSA": "5G NSA",
    "NR_SA": "5G SA",
    "HSPA": "3G",
    "UMTS": "3G",
    "EDGE": "2G",
    "GPRS": "2G",
    "GSM": "2G",
    "CDMA": "2G",
    "EVDO": "3G",
    "UNKNOWN": "未知",
}


def parse_getprop(text: str) -> dict[str, str]:
    """整份 getprop -> 字典（同名键后者覆盖，正常不会出现）。"""
    props: dict[str, str] = {}
    for line in text.splitlines():
        match = _PROP_LINE.match(line.strip())
        if match is None:
            continue
        props[match.group(1)] = match.group(2).strip()
    return props


def first_slot(value: str | None) -> str | None:
    """'LTE,LTE' -> 'LTE'；'46000,' -> '46000'；空串 -> None。"""
    if value is None:
        return None
    for part in str(value).split(","):
        part = part.strip()
        if part and part.lower() not in {"unknown", "null", "n/a"}:
            return part
    return None


def parse_network_types(value: str | None) -> list[str]:
    """'LTE,Unknown' -> ['LTE']。"""
    if not value:
        return []
    result: list[str] = []
    for part in str(value).split(","):
        part = part.strip()
        if part and part.lower() not in {"unknown", "null", "n/a", "none"}:
            result.append(part.upper())
    return result


def network_type_label(value: str | None) -> str | None:
    """制式码 -> '4G' / '5G' 等展示标签。"""
    slot = first_slot(value)
    if not slot:
        return None
    return NETWORK_TYPE_LABELS.get(slot.upper(), slot.upper())


def sim_slot_state(value: str | None, slot: int = 0) -> str | None:
    """'LOADED,ABSENT' -> 'LOADED'。"""
    if not value:
        return None
    parts = [part.strip() for part in str(value).split(",")]
    if 0 <= slot < len(parts):
        return parts[slot] or None
    return None


def prop_or_none(props: dict[str, str], key: str) -> str | None:
    value = props.get(key)
    return value if value else None
