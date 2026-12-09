"""WGS84 / GCJ-02 / BD-09 坐标转换（纯 Python，无第三方依赖）。

地图页显示统一使用 WGS84：
    * ``wgs84`` 原始坐标直接使用；
    * ``gcj02``（国测局/高德）反算回 WGS84；
    * ``bd09``（百度）先转 GCJ-02，再反算回 WGS84；
    * ``image`` 表示纯图片底图，不做地理换算，返回 ``None``。

所有公开函数对非法输入（非数字、非有限值、超出经纬度范围）返回 ``None``，
避免界面把 0,0 或 NaN 当成有效坐标。

English: all public helpers return ``None`` for invalid input. Callers must
treat ``None`` as "no geographic coordinate", never as latitude/longitude 0.
"""

from __future__ import annotations

import math

# Krasovsky 1940 ellipsoid constants required by the GCJ-02 algorithm.
_A = 6378245.0
_EE = 0.00669342162296594323
_X_PI = math.pi * 3000.0 / 180.0

# 中国大致范围（用于判断是否需要 GCJ-02 偏移）
_LON_MIN, _LON_MAX = 73.66, 135.05
_LAT_MIN, _LAT_MAX = 3.86, 53.55


def _coerce_point(lat: object, lon: object) -> tuple[float, float] | None:
    # English: central validation point. Reject NaN/inf and out-of-range values
    # before any algorithm touches them.
    try:
        lat_f = float(lat)  # type: ignore[arg-type]
        lon_f = float(lon)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
        return None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return None
    return lat_f, lon_f


def out_of_china(lat: float, lon: float) -> bool:
    """是否在中国范围外；非法坐标按境外处理。"""
    point = _coerce_point(lat, lon)
    if point is None:
        return True
    lat_f, lon_f = point
    return not (_LON_MIN < lon_f < _LON_MAX and _LAT_MIN < lat_f < _LAT_MAX)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def _wgs84_to_gcj02_inner(lat: float, lon: float) -> tuple[float, float]:
    """不做境外判断的 GCJ-02 正算（反算迭代内部使用）。"""
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1 - _EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrt_magic) * math.pi)
    dlon = (dlon * 180.0) / (_A / sqrt_magic * math.cos(rad_lat) * math.pi)
    return lat + dlat, lon + dlon


def wgs84_to_gcj02(lat: object, lon: object) -> tuple[float, float] | None:
    """WGS84 -> GCJ-02；境外坐标原样返回。"""
    point = _coerce_point(lat, lon)
    if point is None:
        return None
    if out_of_china(*point):
        return point
    return _wgs84_to_gcj02_inner(*point)


def gcj02_to_wgs84(lat: object, lon: object) -> tuple[float, float] | None:
    """GCJ-02 -> WGS84（迭代反算，境外坐标原样返回）。"""
    point = _coerce_point(lat, lon)
    if point is None:
        return None
    if out_of_china(*point):
        return point
    gcj_lat, gcj_lon = point
    wgs_lat, wgs_lon = gcj_lat, gcj_lon
    # English: fixed five-iteration inverse approximation. It is the standard
    # GCJ-02 workaround and is accurate to well below GPS noise for indoor use.
    for _ in range(5):
        calc_lat, calc_lon = _wgs84_to_gcj02_inner(wgs_lat, wgs_lon)
        wgs_lat -= calc_lat - gcj_lat
        wgs_lon -= calc_lon - gcj_lon
    return wgs_lat, wgs_lon


def gcj02_to_bd09(lat: object, lon: object) -> tuple[float, float] | None:
    """GCJ-02 -> BD-09。"""
    point = _coerce_point(lat, lon)
    if point is None:
        return None
    gcj_lat, gcj_lon = point
    z = math.sqrt(gcj_lon * gcj_lon + gcj_lat * gcj_lat) + 0.00002 * math.sin(gcj_lat * _X_PI)
    theta = math.atan2(gcj_lat, gcj_lon) + 0.000003 * math.cos(gcj_lon * _X_PI)
    bd_lon = z * math.cos(theta) + 0.0065
    bd_lat = z * math.sin(theta) + 0.006
    return bd_lat, bd_lon


def bd09_to_gcj02(lat: object, lon: object) -> tuple[float, float] | None:
    """BD-09 -> GCJ-02。"""
    point = _coerce_point(lat, lon)
    if point is None:
        return None
    bd_lat, bd_lon = point
    x = bd_lon - 0.0065
    y = bd_lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * _X_PI)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * _X_PI)
    gcj_lon = z * math.cos(theta)
    gcj_lat = z * math.sin(theta)
    return gcj_lat, gcj_lon


def apply_offset(lat: object, lon: object, source_kind: str | None) -> tuple[float, float] | None:
    """把指定坐标系的经纬度统一转换到 WGS84。

    English: this is the only coordinate-system dispatch used by map/trace
    code. Add new source kinds here rather than branching in GUI widgets.

    ``source_kind`` 取值：``wgs84`` / ``gcj02`` / ``bd09`` / ``image``。
    未知取值或纯图片底图（``image``）返回 ``None``，由界面按「无地理坐标」处理。
    """
    point = _coerce_point(lat, lon)
    if point is None:
        return None
    kind = (source_kind or "").strip().lower()
    if kind == "wgs84":
        return point
    if kind == "gcj02":
        return gcj02_to_wgs84(*point)
    if kind == "bd09":
        gcj = bd09_to_gcj02(*point)
        return gcj02_to_wgs84(*gcj) if gcj is not None else None
    if kind == "image":
        return None
    return None
