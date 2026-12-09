"""解析工具：文本切块、哑值过滤、PLMN 归一化。

Android 的 dumpsys 文本里到处是"哑值"：
    2147483647 / -2147483648   Integer.MAX/MIN，表示"未知"
    [****]                     Android 13+ 对小区标识的强制打码
    -1                         "无"（部分字段是合法值，由调用方决定）
统一在 to_int 里处理，避免 0 / INT_MAX 被当成真实测量写入数据库。
"""

from __future__ import annotations

import re
from typing import Iterable

MASKED = "[****]"
_INT_MAX = 2147483647
_INT_MAX_NEG = -2147483648
_MASKED_VALUES = {MASKED, "****", "null", "None", "", "-"}


def is_masked(value: object) -> bool:
    return str(value).strip() in _MASKED_VALUES


def to_int(value: object, default: int | None = None) -> int | None:
    """安全转 int：打码 / INT_MAX / 非数字一律返回 default。"""
    if value is None:
        return default
    text = str(value).strip().rstrip(",")
    if text in _MASKED_VALUES:
        return default
    try:
        number = int(float(text))
    except (TypeError, ValueError):
        return default
    if number in (_INT_MAX, _INT_MAX_NEG):
        return default
    return number


def to_float(value: object, default: float | None = None) -> float | None:
    if value is None:
        return default
    text = str(value).strip()
    if text in _MASKED_VALUES:
        return default
    try:
        number = float(text)
    except (TypeError, ValueError):
        return default
    if number in (float(_INT_MAX), float(_INT_MAX_NEG)):
        return default
    return number


def in_range(value: float | int | None, low: float, high: float) -> bool:
    return value is not None and low <= float(value) <= high


def find_value(pattern: str, text: str, group: int = 1) -> str | None:
    match = re.search(pattern, text)
    if match is None:
        return None
    return match.group(group)


def find_int(pattern: str, text: str, group: int = 1, default: int | None = None) -> int | None:
    return to_int(find_value(pattern, text, group), default)


def find_ints(pattern: str, text: str) -> list[int]:
    return [int(m) for m in re.findall(pattern, text)]


def parse_int_list(value: str | None) -> list[int]:
    """`[20000]` / `[1, 3]` -> [20000] / [1, 3]。"""
    if not value:
        return []
    return [int(m) for m in re.findall(r"-?\d+", value)]


def parse_str_list(value: str | None) -> list[str]:
    """`{DATA,MMS}` / `[nsa]` -> ['DATA', 'MMS']。"""
    if not value:
        return []
    return [part.strip() for part in re.split(r"[,\s]+", value.strip("{}[] ")) if part.strip()]


def slice_braces(text: str, open_index: int) -> tuple[str, int]:
    """从 text[open_index] == '{' 开始，返回 (花括号内文本, 右括号下标)。"""
    if open_index >= len(text) or text[open_index] != "{":
        raise ValueError(f"slice_braces 需要从 '{{' 开始：{text[open_index:open_index + 20]!r}")
    depth = 0
    for index in range(open_index, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_index + 1 : index], index
    return text[open_index + 1 :], len(text)


def find_block(text: str, marker: str) -> str | None:
    """找到 `marker={...}` 并返回花括号内部文本（支持嵌套）。"""
    start = text.find(marker)
    if start < 0:
        return None
    brace = text.find("{", start + len(marker))
    if brace < 0:
        return None
    inner, _ = slice_braces(text, brace)
    return inner


def first_non_empty(values: Iterable[object]) -> object | None:
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def norm_plmn(value: str | None) -> tuple[int | None, str | None]:
    """'46000' / '46000,' / '46015' -> (460, '00') / (460, '15')。

    5 位按 MNC 2 位（中国全为 2 位），6 位按 MNC 3 位。
    """
    if not value:
        return None, None
    digits = re.sub(r"\D", "", str(value).split(",")[0])
    if len(digits) not in (5, 6):
        return None, None
    mcc = int(digits[:3])
    mnc = digits[3:]
    return mcc, mnc


def operator_from_plmn(plmn: str | None) -> str | None:
    """PLMN -> cmcc/cucc/ctcc/cbnet/other。

    其中 ``cbnet``（中国广电）只用于界面显示，不写入 ``t_project.operator``
    的 CHECK 枚举；工程表仍只接受 cmcc/cucc/ctcc/other。

    English: this is a display-code resolver, not a persistence enum. Do not
    feed ``cbnet`` into a project row without mapping it to ``other``.
    """
    mcc, mnc = norm_plmn(plmn)
    if mcc != 460 or mnc is None:
        return "other" if mcc else None
    if mnc in {"00", "02", "04", "07", "08"}:
        return "cmcc"
    if mnc in {"01", "06", "09"}:
        return "cucc"
    if mnc in {"03", "05", "11"}:
        return "ctcc"
    if mnc in {"15", "20"}:
        # 中国广电（46015 / 46020）。只用于显示，不写入 t_project.operator。
        return "cbnet"
    return "other"
