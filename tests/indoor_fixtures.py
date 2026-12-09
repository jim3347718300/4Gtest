"""室内配准/热力图测试夹具：生成已知相似变换的 GPS 基点与轨迹。

已知像素变换（图片 y 向上中间坐标）：

    u = 5 * E + 100
    v_up = 5 * N + 100

因此 ``pixel_to_lonlat(px, py)`` 能造出与平面图像素严格对应的 GPS，
测试可以验证“标定后坐标能回到原位”，而不是只验证字段非空。
"""

from __future__ import annotations

from typing import Any

from db.models import Project
from services.indoor_calibration_service import IndoorCalibrationService
from services.indoor_geometry import enu_to_lonlat
from services.map_service import MapService
from services.point_template_service import PointTemplateService, TemplateSet
from tests.map_fixtures import make_png

ORIGIN_LAT = 30.0
ORIGIN_LON = 120.0
KNOWN_SCALE_PX_PER_M = 5.0
KNOWN_TX = 100.0
KNOWN_TY = 100.0


class IndoorFixture:
    def __init__(
        self,
        db,
        project_service,
        *,
        width: int = 400,
        height: int = 300,
        point_count: int = 4,
        project_no: str = "P-INDOOR",
    ) -> None:
        self.db = db
        self.width = int(width)
        self.height = int(height)
        self.project_id = int(
            project_service.create_project(
                Project(
                    project_no=project_no,
                    survey_time="2026-12-09",
                    site_name="室内测试站",
                )
            )
        )
        self.points_service = PointTemplateService(db)
        self.points_service.initialize(self.project_id, ["1F"], TemplateSet())
        self.points = list(self.points_service.list_points(self.project_id, "1F"))[:point_count]
        self.map_service = MapService(db)
        self.imported = self.map_service.import_floor_map(
            self.project_id,
            "1F",
            make_png(self.width, self.height),
        )
        self.calibration = IndoorCalibrationService(db)
        self.session_id = int(
            db.execute(
                "INSERT INTO t_test_session (project_id, session_name, start_time) "
                "VALUES (?, ?, ?)",
                (self.project_id, "室内会话", "2026-12-09 10:00:00"),
            ).lastrowid
        )
        self._markers: dict[int, int] = {}
        self._trace_index = 0
        self._scan_index = 0

    # ------------------------------------------------------------------
    @property
    def map_id(self) -> int:
        return int(self.imported.map_id)

    def point(self, index: int) -> Any:
        return self.points[index]

    def point_id(self, index: int) -> int:
        return int(self.points[index]["point_id"])

    def place_marker(self, index: int, pixel: tuple[float, float]) -> int:
        point_id = self.point_id(index)
        marker_id = self.map_service.place_marker(
            self.map_id,
            point_id,
            float(pixel[0]) / (self.width - 1),
            float(pixel[1]) / (self.height - 1),
        )
        self._markers[point_id] = int(marker_id)
        return int(marker_id)

    def marker_id(self, index: int) -> int:
        return int(self._markers[self.point_id(index)])

    def mark_anchor(self, index: int, enabled: bool = True) -> None:
        self.calibration.set_anchor_flag(self.marker_id(index), enabled)

    # ------------------------------------------------------------------
    def pixel_to_lonlat(self, pixel: tuple[float, float]) -> tuple[float, float]:
        """返回 ``(lat, lon)``，方便直接写 t_sample_trace。"""
        east = (float(pixel[0]) - KNOWN_TX) / KNOWN_SCALE_PX_PER_M
        north = ((self.height - 1 - float(pixel[1])) - KNOWN_TY) / KNOWN_SCALE_PX_PER_M
        lon, lat = enu_to_lonlat(
            east,
            north,
            origin_lat=ORIGIN_LAT,
            origin_lon=ORIGIN_LON,
        )
        return lat, lon

    def add_trace(
        self,
        index: int,
        pixel: tuple[float, float] | None = None,
        *,
        lat: float | None = None,
        lon: float | None = None,
        rsrp: float = -80.0,
        rsrq: float = -10.0,
        sinr: float = 15.0,
        pci: int = 42,
        ci: int | None = None,
        enb_id: int | None = 1000,
        earfcn: int = 1300,
        band: str = "B3",
        sample_time: str | None = None,
        accuracy_h: float | None = 8.0,
    ) -> int:
        if (lat is None or lon is None) and pixel is not None:
            lat, lon = self.pixel_to_lonlat(pixel)
        if sample_time is None:
            self._trace_index += 1
            sample_time = f"2026-12-09 10:00:{self._trace_index:02d}"
        cursor = self.db.execute(
            "INSERT INTO t_sample_trace "
            "(session_id, project_id, point_id, sample_time, rsrp, rsrq, sinr, pci, ci, "
            "enb_id, earfcn, band, latitude, longitude, accuracy_h) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.session_id,
                self.project_id,
                self.point_id(index),
                sample_time,
                rsrp,
                rsrq,
                sinr,
                pci,
                100 + index if ci is None else int(ci),
                enb_id,
                earfcn,
                band,
                lat,
                lon,
                accuracy_h,
            ),
        )
        return int(cursor.lastrowid or 0)

    def add_anchor(
        self,
        index: int,
        pixel: tuple[float, float],
        **trace_fields: Any,
    ) -> int:
        marker_id = self.place_marker(index, pixel)
        self.mark_anchor(index, True)
        self.add_trace(index, pixel, **trace_fields)
        return marker_id

    def add_scan(
        self,
        pixel: tuple[float, float],
        *,
        rsrp: float = -80.0,
        rsrq: float = -10.0,
        sinr: float = 15.0,
        pci: int = 42,
        ci: int | None = None,
        enb_id: int | None = 1000,
        earfcn: int = 1300,
        band: str = "B3",
        sample_time: str | None = None,
        accuracy_h: float | None = 8.0,
        map_id: int | None = None,
    ) -> int:
        """直接写一条扫图样本（不创建点位/轨迹），用于热力图融合测试。"""
        lat, lon = self.pixel_to_lonlat(pixel)
        if sample_time is None:
            self._scan_index += 1
            sample_time = f"2026-12-09 11:00:{self._scan_index:02d}"
        cursor = self.db.execute(
            "INSERT INTO t_heatmap_scan "
            "(project_id, map_id, sample_time, rsrp, rsrq, sinr, pci, ci, enb_id, "
            "earfcn, band, latitude, longitude, accuracy_h) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.project_id,
                self.map_id if map_id is None else int(map_id),
                sample_time,
                rsrp,
                rsrq,
                sinr,
                pci,
                200 + self._scan_index if ci is None else int(ci),
                enb_id,
                earfcn,
                band,
                lat,
                lon,
                accuracy_h,
            ),
        )
        return int(cursor.lastrowid or 0)
