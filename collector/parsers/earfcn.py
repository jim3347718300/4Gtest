"""频点换算：EARFCN <-> 频段 / 频率 / 上行频点；NR-ARFCN 只做识别不进库。

数据来自 3GPP TS 36.101 Table 5.7.3-1（只收国内常见频段，够用即可）。
所有函数对非法输入返回 None，绝不抛异常——采集链路里不该因为一个脏值中断。
"""

from __future__ import annotations

# band: (下行低端MHz, 下行高端MHz, 上行低端MHz, 上行高端MHz, N_DL_offset, N_UL_offset)
LTE_BANDS: dict[int, tuple[float, float, float, float, int, int]] = {
    1: (2110.0, 2170.0, 1920.0, 1980.0, 0, 18000),
    2: (1930.0, 1990.0, 1850.0, 1910.0, 600, 18600),
    3: (1805.0, 1880.0, 1710.0, 1785.0, 1200, 19200),
    4: (2110.0, 2155.0, 1710.0, 1755.0, 1950, 19950),
    5: (869.0, 894.0, 824.0, 849.0, 2400, 20400),
    7: (2620.0, 2690.0, 2500.0, 2570.0, 2750, 20750),
    8: (925.0, 960.0, 880.0, 915.0, 3450, 21450),
    12: (729.0, 746.0, 699.0, 716.0, 5010, 23010),
    13: (746.0, 756.0, 777.0, 787.0, 5180, 23180),
    17: (734.0, 746.0, 704.0, 716.0, 5730, 23730),
    18: (860.0, 875.0, 815.0, 830.0, 5850, 23850),
    19: (875.0, 890.0, 830.0, 845.0, 6000, 24000),
    20: (791.0, 821.0, 832.0, 862.0, 6150, 24150),
    25: (1930.0, 1995.0, 1850.0, 1915.0, 8040, 26040),
    26: (859.0, 894.0, 814.0, 849.0, 8690, 26690),
    28: (758.0, 803.0, 703.0, 748.0, 9210, 27210),
    34: (2010.0, 2025.0, 2010.0, 2025.0, 36200, 36200),
    38: (2570.0, 2620.0, 2570.0, 2620.0, 37750, 37750),
    39: (1880.0, 1920.0, 1880.0, 1920.0, 38250, 38250),
    40: (2300.0, 2400.0, 2300.0, 2400.0, 38650, 38650),
    41: (2496.0, 2690.0, 2496.0, 2690.0, 39650, 39650),
    42: (3400.0, 3600.0, 3400.0, 3600.0, 41590, 41590),
    43: (3600.0, 3800.0, 3600.0, 3800.0, 43590, 43590),
    66: (2110.0, 2200.0, 1710.0, 1780.0, 66436, 131972),
}

MAX_LTE_EARFCN = 262143

# 国内常见 NR 频段（MHz 范围），仅用于把 NR-ARFCN 翻译成 "n41" 这类标签
NR_BANDS: dict[int, tuple[float, float]] = {
    1: (2110.0, 2170.0),
    3: (1805.0, 1880.0),
    5: (869.0, 894.0),
    8: (925.0, 960.0),
    28: (758.0, 803.0),
    41: (2496.0, 2690.0),
    78: (3300.0, 3800.0),
    79: (4400.0, 5000.0),
}


def is_valid_lte_earfcn(earfcn: int | None) -> bool:
    return earfcn is not None and 0 <= int(earfcn) <= MAX_LTE_EARFCN


def band_number_from_earfcn(earfcn: int | None) -> int | None:
    """EARFCN -> LTE band 号（查不到返回 None，例如 154570 这类 NR 频点）。"""
    if not is_valid_lte_earfcn(earfcn):
        return None
    for band, (dl_low, dl_high, _ul_low, _ul_high, n_off, _n_ul_off) in LTE_BANDS.items():
        span = int(round((dl_high - dl_low) / 0.1))
        if n_off <= int(earfcn) <= n_off + span:
            return band
    return None


def band_from_earfcn(earfcn: int | None) -> str | None:
    band = band_number_from_earfcn(earfcn)
    return band_label(band) if band else None


def band_label(band: int | str | None) -> str | None:
    """40 / '40' / 'B40' / 'n41' -> 'B40' / 'n41'。"""
    if band is None:
        return None
    text = str(band).strip().upper()
    if not text:
        return None
    if text.startswith("N") and text[1:].isdigit():
        return "n" + str(int(text[1:]))
    if text.startswith("B") and text[1:].isdigit():
        return "B" + str(int(text[1:]))
    digits = "".join(ch for ch in text if ch.isdigit())
    return f"B{int(digits)}" if digits else None


# 3GPP 中的 TDD 频段（国内常用 34/38/39/40/41，其余一并列出便于其它地区读数）
TDD_BANDS = frozenset({33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 50, 51, 52, 53})


def band_number(band: int | str | None) -> int | None:
    """'B40' / '40' / 'n41' -> 40 / 41（取不到数字返回 None）。"""
    if band is None:
        return None
    digits = "".join(ch for ch in str(band) if ch.isdigit())
    return int(digits) if digits else None


def band_duplex(band: int | str | None) -> str | None:
    """频段 -> 'TDD' / 'FDD'；非 LTE 已知频段返回 None。"""
    number = band_number(band)
    if number is None or number not in LTE_BANDS:
        return None
    return "TDD" if number in TDD_BANDS else "FDD"


def earfcn_to_dl_mhz(earfcn: int | None) -> float | None:
    """F_DL = F_DL_low + 0.1 * (N_DL - N_Offs-DL)。"""
    band = band_number_from_earfcn(earfcn)
    if band is None or earfcn is None:
        return None
    dl_low, _dl_high, _ul_low, _ul_high, n_off, _n_ul_off = LTE_BANDS[band]
    return round(dl_low + 0.1 * (int(earfcn) - n_off), 3)


def earfcn_ul_from_dl(earfcn: int | None) -> int | None:
    """同一 band 内：N_UL = N_DL - (N_Offs-DL - N_Offs-UL)。"""
    band = band_number_from_earfcn(earfcn)
    if band is None or earfcn is None:
        return None
    _dl_low, _dl_high, _ul_low, _ul_high, n_off, n_ul_off = LTE_BANDS[band]
    return int(earfcn) - (n_off - n_ul_off)


def bandwidth_from_khz(value: int | float | None) -> float | None:
    """mCellBandwidths 单位 kHz：20000 -> 20.0 MHz；越界值返回 None。"""
    if value is None:
        return None
    try:
        khz = float(value)
    except (TypeError, ValueError):
        return None
    if not 700.0 <= khz <= 100000.0:
        return None
    return round(khz / 1000.0, 2)


def nr_arfcn_to_mhz(arfcn: int | None) -> float | None:
    """3GPP TS 38.104：0-3000MHz 用 5kHz 步进，3-24.25GHz 用 15kHz 步进。"""
    if arfcn is None or not 0 <= int(arfcn) <= 3279165:
        return None
    n = int(arfcn)
    if n < 600000:
        return round(n * 0.005, 3)
    return round(3000.0 + (n - 600000) * 0.015, 3)


def nr_band_label(arfcn: int | None) -> str | None:
    """NR-ARFCN -> 'n41' 等标签（查不到返回 None）。"""
    mhz = nr_arfcn_to_mhz(arfcn)
    if mhz is None:
        return None
    for band, (low, high) in NR_BANDS.items():
        if low <= mhz <= high:
            return f"n{band}"
    return None
