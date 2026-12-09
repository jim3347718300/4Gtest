"""采样序列的统计汇总：均值 / 极值 / 标准差 / 中位数，并用 MAD 稳健剔除离群点。

为什么不用 3σ：室内采样经常只有 5~10 个点，均值和标准差本身被离群值污染。
MAD（中位数绝对偏差）对少量异常更稳，符合"电梯口突然掉到 -120dBm"的真实场景。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from statistics import median, pstdev
from typing import Any, Iterable

MAD_SCALE = 1.4826  # 正态分布下 MAD * 1.4826 ≈ σ
DEFAULT_MAD_K = 3.0
MIN_SAMPLES_FOR_OUTLIER = 4


@dataclass(frozen=True)
class StatSummary:
    """一组数值的汇总（全部保留两位小数）。"""

    count: int = 0
    avg: float | None = None
    min: float | None = None
    max: float | None = None
    std: float | None = None
    median: float | None = None
    dropped: int = 0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def clean_values(values: Iterable[Any]) -> list[float]:
    """过滤 None / 非数字 / NaN。"""
    result: list[float] = []
    for value in values:
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number != number:  # NaN
            continue
        result.append(number)
    return result


def drop_outliers(
    values: Iterable[Any], *, mad_k: float = DEFAULT_MAD_K
) -> tuple[list[float], list[float]]:
    """返回 (保留, 剔除)；样本少于 4 个或 MAD 为 0 时不剔除。"""
    cleaned = clean_values(values)
    if len(cleaned) < MIN_SAMPLES_FOR_OUTLIER:
        return cleaned, []
    center = median(cleaned)
    deviations = [abs(value - center) for value in cleaned]
    mad = median(deviations)
    if mad <= 0:
        return cleaned, []
    limit = mad_k * MAD_SCALE * mad
    kept = [value for value in cleaned if abs(value - center) <= limit]
    dropped = [value for value in cleaned if abs(value - center) > limit]
    if not kept:  # 极端情况（全部被判离群）时退回原序列，避免写入空值
        return cleaned, []
    return kept, dropped


def summarize(values: Iterable[Any], *, drop: bool = True, mad_k: float = DEFAULT_MAD_K) -> StatSummary:
    """数值序列 -> 汇总；drop=True 时先按 MAD 剔除离群点。"""
    cleaned = clean_values(values)
    if not cleaned:
        return StatSummary()
    kept, dropped = drop_outliers(cleaned, mad_k=mad_k) if drop else (cleaned, [])
    return StatSummary(
        count=len(kept),
        avg=round(sum(kept) / len(kept), 2),
        min=round(min(kept), 2),
        max=round(max(kept), 2),
        std=round(pstdev(kept), 2) if len(kept) > 1 else 0.0,
        median=round(median(kept), 2),
        dropped=len(dropped),
    )


def mode_of(values: Iterable[Any]) -> Any:
    """出现次数最多的取值（相同次数取先出现的），全空返回 None。"""
    cleaned = [value for value in values if value is not None and value != ""]
    if not cleaned:
        return None
    counter = Counter(cleaned)
    best = max(counter.items(), key=lambda item: (item[1], -cleaned.index(item[0])))
    return best[0]


def ratio_matching(values: Iterable[Any], predicate) -> float:
    """满足条件的样本占比（0~1），空序列返回 0。"""
    items = [value for value in values if value is not None]
    if not items:
        return 0.0
    return sum(1 for value in items if predicate(value)) / len(items)
