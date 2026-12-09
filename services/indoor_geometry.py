"""室内平面图配准的纯数学部分（不依赖 Qt / 数据库）。

室内没有稳定的 GPS 轨迹时，现场人员会在靠窗位置选 3 个以上点位作为“GPS 基点”：

    (lon, lat) -> 局部 ENU(m) -> 平面图像素 -> 归一化坐标

局部 ENU 采用小范围近似（一栋楼的尺度误差可忽略）：

    E = (lon - lon0) * 111320 * cos(lat0)
    N = (lat - lat0) * 110540

像素坐标采用 4 参数相似变换（缩放 + 旋转 + 平移，不允许拉伸/错切）：

    u = a*E - b*N + tx
    v = b*E + a*N + ty

    像素/米 = hypot(a, b)
    旋转角  = atan2(b, a)

这里只放可单测的数学函数；锚点采集、落库和失效规则在
``services.indoor_calibration_service``，页面不直接调用本模块写库。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

# 小范围局部坐标近似（米/度）
METERS_PER_DEG_LAT = 110540.0
METERS_PER_DEG_LON = 111320.0


class IndoorGeometryError(ValueError):
    """坐标/控制点不满足配准条件（提示语可直接展示）。"""


def local_enu(
    latitude: float,
    longitude: float,
    *,
    origin_lat: float,
    origin_lon: float,
) -> tuple[float, float]:
    """经纬度 -> 以 origin 为原点的局部 ENU（E, N，单位米）。"""
    lat = float(latitude)
    lon = float(longitude)
    if not -90.0 <= lat <= 90.0:
        raise IndoorGeometryError(f"纬度超出范围：{lat}")
    if not -180.0 <= lon <= 180.0:
        raise IndoorGeometryError(f"经度超出范围：{lon}")
    east = (lon - float(origin_lon)) * METERS_PER_DEG_LON * math.cos(
        math.radians(float(origin_lat))
    )
    north = (lat - float(origin_lat)) * METERS_PER_DEG_LAT
    return float(east), float(north)


def enu_to_lonlat(
    east: float,
    north: float,
    *,
    origin_lat: float,
    origin_lon: float,
) -> tuple[float, float]:
    """局部 ENU（米）-> 经纬度（WGS84）。"""
    lat = float(origin_lat) + float(north) / METERS_PER_DEG_LAT
    lon = float(origin_lon) + float(east) / (
        METERS_PER_DEG_LON * math.cos(math.radians(float(origin_lat)))
    )
    return float(lon), float(lat)


def collinearity_ratio(points: Iterable[tuple[float, float]]) -> float:
    """返回点集协方差最小/最大特征值之比；越小越接近一条直线。

    3 个控制点若共线，相似变换在垂直方向没有约束，必须拒绝。
    完全重合的点返回 0。
    """
    values = [(float(x), float(y)) for x, y in points]
    if len(values) < 3:
        return 0.0
    mean_x = sum(x for x, _ in values) / len(values)
    mean_y = sum(y for _, y in values) / len(values)
    sxx = sum((x - mean_x) ** 2 for x, _ in values)
    syy = sum((y - mean_y) ** 2 for _, y in values)
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in values)
    trace = sxx + syy
    if trace <= 1e-12:
        return 0.0
    disc = math.sqrt(max(0.0, (sxx - syy) ** 2 + 4.0 * sxy * sxy))
    lambda_max = (trace + disc) / 2.0
    lambda_min = (trace - disc) / 2.0
    if lambda_max <= 1e-12:
        return 0.0
    return max(0.0, lambda_min / lambda_max)


def ensure_non_collinear(
    points: Iterable[tuple[float, float]],
    *,
    label: str = "GPS 基点",
    min_ratio: float = 1e-4,
) -> float:
    ratio = collinearity_ratio(points)
    if ratio < min_ratio:
        raise IndoorGeometryError(
            f"{label}几乎在一条直线上，无法确定旋转和楼层尺度；"
            "请选择分布在不同方向的靠窗点位（建议 4~6 个）"
        )
    return ratio


def _solve_linear(matrix: Sequence[Sequence[float]], vector: Sequence[float]) -> list[float]:
    """部分主元高斯消元（4x4）；奇异时抛 IndoorGeometryError。"""
    size = len(vector)
    if size == 0 or any(len(row) != size for row in matrix):
        raise IndoorGeometryError("配准方程维度不正确")
    augmented = [
        [float(matrix[row][col]) for col in range(size)] + [float(vector[row])]
        for row in range(size)
    ]
    for column in range(size):
        pivot = max(range(column, size), key=lambda row: abs(augmented[row][column]))
        if abs(augmented[pivot][column]) < 1e-12:
            raise IndoorGeometryError(
                "GPS 基点不足或分布退化（共线/重合），请重新选择至少 3 个不同方向的点位"
            )
        if pivot != column:
            augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
        divisor = augmented[column][column]
        for index in range(column, size + 1):
            augmented[column][index] /= divisor
        for row in range(size):
            if row == column:
                continue
            factor = augmented[row][column]
            if abs(factor) < 1e-15:
                continue
            for index in range(column, size + 1):
                augmented[row][index] -= factor * augmented[column][index]
    return [augmented[row][size] for row in range(size)]


@dataclass(frozen=True)
class SimilaritySolution:
    """一次最小二乘拟合的结果（像素单位）。"""

    a: float
    b: float
    tx: float
    ty: float
    rms_px: float
    max_residual_px: float
    residuals_px: tuple[float, ...]

    @property
    def scale_px_per_m(self) -> float:
        return math.hypot(self.a, self.b)

    @property
    def scale_m_per_px(self) -> float:
        scale = self.scale_px_per_m
        return 1.0 / scale if scale > 0 else 0.0

    @property
    def rotation_deg(self) -> float:
        return math.degrees(math.atan2(self.b, self.a))


def fit_similarity(
    world_points: Sequence[tuple[float, float]],
    pixel_points: Sequence[tuple[float, float]],
) -> SimilaritySolution:
    """最小二乘拟合 4 参数相似变换（world ENU -> image pixel）。

    使用中心化坐标构造正规方程，避免经纬度原点造成的大数相减误差。
    """
    world = [(float(x), float(y)) for x, y in world_points]
    pixels = [(float(u), float(v)) for u, v in pixel_points]
    if len(world) != len(pixels):
        raise IndoorGeometryError("世界坐标与像素坐标数量不一致")
    if len(world) < 3:
        raise IndoorGeometryError("至少需要 3 个 GPS 基点才能计算室内配准")
    ensure_non_collinear(world, label="GPS 基点（经纬度）")
    ensure_non_collinear(pixels, label="GPS 基点（平面图位置）")

    mean_e = sum(x for x, _ in world) / len(world)
    mean_n = sum(y for _, y in world) / len(world)
    mean_u = sum(x for x, _ in pixels) / len(pixels)
    mean_v = sum(y for _, y in pixels) / len(pixels)

    normal = [[0.0 for _ in range(4)] for _ in range(4)]
    rhs = [0.0 for _ in range(4)]
    for (east, north), (u, v) in zip(world, pixels):
        de = east - mean_e
        dn = north - mean_n
        du = u - mean_u
        dv = v - mean_v
        rows = (
            (de, -dn, 1.0, 0.0, du),
            (dn, de, 0.0, 1.0, dv),
        )
        for r0, r1, r2, r3, value in rows:
            coefficients = (r0, r1, r2, r3)
            for row in range(4):
                for column in range(4):
                    normal[row][column] += coefficients[row] * coefficients[column]
            for row in range(4):
                rhs[row] += coefficients[row] * value

    a0, b0, tx0, ty0 = _solve_linear(normal, rhs)
    tx = tx0 + mean_u - a0 * mean_e + b0 * mean_n
    ty = ty0 + mean_v - b0 * mean_e - a0 * mean_n

    residuals: list[float] = []
    for (east, north), (u, v) in zip(world, pixels):
        predicted_u = a0 * east - b0 * north + tx
        predicted_v = b0 * east + a0 * north + ty
        residuals.append(math.hypot(predicted_u - u, predicted_v - v))
    rms = math.sqrt(sum(value * value for value in residuals) / len(residuals))
    return SimilaritySolution(
        a=float(a0),
        b=float(b0),
        tx=float(tx),
        ty=float(ty),
        rms_px=float(rms),
        max_residual_px=float(max(residuals) if residuals else 0.0),
        residuals_px=tuple(float(value) for value in residuals),
    )


@dataclass(frozen=True)
class SimilarityTransform:
    """可持久化的相似变换（经纬度 <-> 归一化平面图坐标）。"""

    a: float
    b: float
    tx: float
    ty: float
    origin_lat: float
    origin_lon: float
    image_width: int
    image_height: int

    def __post_init__(self) -> None:
        if self.image_width <= 1 or self.image_height <= 1:
            raise IndoorGeometryError("平面图像素尺寸非法，无法建立配准")
        if math.hypot(self.a, self.b) <= 1e-12:
            raise IndoorGeometryError("配准缩放系数为 0，无法换算坐标")

    @property
    def scale_px_per_m(self) -> float:
        return math.hypot(self.a, self.b)

    @property
    def scale_m_per_px(self) -> float:
        return 1.0 / self.scale_px_per_m

    @property
    def rotation_deg(self) -> float:
        return math.degrees(math.atan2(self.b, self.a))

    def lonlat_to_world(self, latitude: float, longitude: float) -> tuple[float, float]:
        return local_enu(
            latitude,
            longitude,
            origin_lat=self.origin_lat,
            origin_lon=self.origin_lon,
        )

    def world_to_lonlat(self, east: float, north: float) -> tuple[float, float]:
        return enu_to_lonlat(
            east,
            north,
            origin_lat=self.origin_lat,
            origin_lon=self.origin_lon,
        )

    def world_to_normalized(self, east: float, north: float) -> tuple[float, float]:
        # 先把 ENU 投到“图片 y 向上”的中间坐标；输出时再翻转成屏幕 y 向下。
        u = self.a * float(east) - self.b * float(north) + self.tx
        v_up = self.b * float(east) + self.a * float(north) + self.ty
        return (
            u / float(self.image_width - 1),
            1.0 - v_up / float(self.image_height - 1),
        )

    def normalized_to_world(self, x_norm: float, y_norm: float) -> tuple[float, float]:
        u = float(x_norm) * (self.image_width - 1)
        v_up = (1.0 - float(y_norm)) * (self.image_height - 1)
        du = u - self.tx
        dv = v_up - self.ty
        scale_sq = self.a * self.a + self.b * self.b
        east = (self.a * du + self.b * dv) / scale_sq
        north = (-self.b * du + self.a * dv) / scale_sq
        return float(east), float(north)

    def lonlat_to_normalized(
        self, latitude: float, longitude: float
    ) -> tuple[float, float]:
        east, north = self.lonlat_to_world(latitude, longitude)
        return self.world_to_normalized(east, north)

    def normalized_to_lonlat(self, x_norm: float, y_norm: float) -> tuple[float, float]:
        east, north = self.normalized_to_world(x_norm, y_norm)
        return self.world_to_lonlat(east, north)

    def contains_normalized(self, x_norm: float, y_norm: float, *, margin: float = 0.02) -> bool:
        return (
            -margin <= float(x_norm) <= 1.0 + margin
            and -margin <= float(y_norm) <= 1.0 + margin
        )

    def to_payload(self) -> dict[str, object]:
        return {
            "version": 1,
            "kind": "similarity",
            "srid": 4326,
            "origin": {"lat": self.origin_lat, "lon": self.origin_lon},
            "matrix": {
                "a": self.a,
                "b": self.b,
                "tx": self.tx,
                "ty": self.ty,
            },
            "image": {"width": self.image_width, "height": self.image_height},
            "scale_px_per_m": self.scale_px_per_m,
            "scale_m_per_px": self.scale_m_per_px,
            "rotation_deg": self.rotation_deg,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> "SimilarityTransform":
        if not payload:
            raise IndoorGeometryError("该平面图尚未完成室内配准")
        try:
            origin = payload["origin"]
            matrix = payload["matrix"]
            image = payload["image"]
            if not isinstance(origin, Mapping) or not isinstance(matrix, Mapping):
                raise TypeError
            if not isinstance(image, Mapping):
                raise TypeError
            return cls(
                a=float(matrix["a"]),
                b=float(matrix["b"]),
                tx=float(matrix["tx"]),
                ty=float(matrix["ty"]),
                origin_lat=float(origin["lat"]),
                origin_lon=float(origin["lon"]),
                image_width=int(image["width"]),
                image_height=int(image["height"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise IndoorGeometryError(f"室内配准参数损坏：{exc}") from exc
