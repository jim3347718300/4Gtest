"""只读查询服务：界面列表、点位详情、工程统计、导出数据统一从这里取。

全部直接读 survey_data.db（含视图），不维护内存副本，保证"库是唯一数据源"。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from db.database import DatabaseManager
from db.dao.gnss_dao import GnssSampleDAO, GnssSatelliteDAO
from db.dao.neighbor_cell_dao import NeighborCellDAO
from db.dao.performance_dao import PerformanceDAO
from db.dao.photo_dao import PointPhotoDAO
from db.dao.project_dao import ProjectDAO
from db.dao.rf_event_dao import RfEventDAO
from db.dao.sample_point_dao import SamplePointDAO
from db.dao.serving_cell_dao import ServingCellDAO
from db.dao.voice_call_dao import VoiceCallDAO
from db.exceptions import RecordNotFoundError


class QueryService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.project_dao = ProjectDAO(db)
        self.point_dao = SamplePointDAO(db)
        self.serving_dao = ServingCellDAO(db)
        self.neighbor_dao = NeighborCellDAO(db)
        self.gnss_dao = GnssSampleDAO(db)
        self.satellite_dao = GnssSatelliteDAO(db)
        self.performance_dao = PerformanceDAO(db)
        self.voice_dao = VoiceCallDAO(db)
        self.event_dao = RfEventDAO(db)
        self.photo_dao = PointPhotoDAO(db)

    # ------------------------------------------------------------------
    # 工程
    # ------------------------------------------------------------------
    def project_overview(self, limit: int | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM v_project_summary ORDER BY project_id DESC"
        params: tuple[Any, ...] = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (int(limit),)
        return self.db.query_all(sql, params)

    def project_summary(self, project_id: int) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM v_project_summary WHERE project_id = ?", (project_id,))
        if row is None:
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")
        return dict(row)

    def project_aggregate(self, project_id: int, floor: str | None = None) -> dict[str, Any]:
        """工程/楼层汇总：点位进度 + 射频指标 + 性能 + 事件分布。

        ``floor`` 为空时统计整个工程；传入楼层后所有分项都只看该层，
        保证结果页选择楼层后导出的 CSV / PDF 与界面一致。
        """
        project = self.project_dao.get(project_id)
        if project is None:
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")
        return {
            "project": dict(project),
            "points": self.point_dao.stats(project_id, floor=floor),
            "serving": self.serving_dao.aggregate_project(project_id, floor=floor),
            "performance": self.performance_dao.aggregate_project(project_id, floor=floor),
            "events": {
                str(row["event_type"]): int(row["cnt"])
                for row in self.event_dao.count_by_type(project_id, floor=floor)
            },
        }

    def resume_info(self, project_id: int) -> dict[str, Any]:
        """断点续测所需信息：进度 + 下一个待测点位。"""
        if self.project_dao.get(project_id) is None:
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")
        next_point = self.point_dao.get_next_pending(project_id)
        return {
            "stats": self.point_dao.stats(project_id),
            "next_point": dict(next_point) if next_point is not None else None,
        }

    # ------------------------------------------------------------------
    # 采样点
    # ------------------------------------------------------------------
    def point_list(self, project_id: int, floor: str | None = None) -> list[sqlite3.Row]:
        sql = """
            SELECT v.*, sp.location_desc, sp.remark,
                   g.gnss_latitude, g.gnss_longitude, g.gnss_altitude,
                   g.gnss_accuracy, g.satellite_count, g.gnss_used,
                   g.mean_cn0 AS gnss_mean_cn0, g.gnss_fix_time, g.gnss_sample_time,
                   ph.photo_count, ph.last_captured_at AS photo_last_time
              FROM v_point_full v
              JOIN t_sample_point sp ON sp.point_id = v.point_id
              LEFT JOIN v_point_gnss g ON g.point_id = v.point_id
              LEFT JOIN v_point_photo ph ON ph.point_id = v.point_id
             WHERE v.project_id = :pid
        """
        params: dict[str, Any] = {"pid": project_id}
        if floor is not None:
            sql += " AND v.floor = :floor"
            params["floor"] = floor
        sql += " ORDER BY v.point_id"
        return self.db.query_all(sql, params)

    def point_detail(self, point_id: int) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM v_point_full WHERE point_id = ?", (point_id,))
        if row is None:
            raise RecordNotFoundError(f"采样点不存在：point_id={point_id}")
        detail = dict(row)
        detail["voice"] = self.voice_dao.stats(point_id)
        detail["neighbor"] = self.neighbor_dao.freq_stats(point_id)
        detail["event_cnt"] = int(
            self.db.query_scalar("SELECT COUNT(*) FROM t_rf_event WHERE point_id = ?", (point_id,)) or 0
        )
        return detail

    def point_gnss(self, point_id: int) -> dict[str, Any] | None:
        """点位最新一条定位（没有定位记录时返回 None，不伪造 0,0）。"""
        row = self.gnss_dao.latest_by_point(point_id)
        return dict(row) if row is not None else None

    def point_gnss_satellites(self, point_id: int) -> list[dict[str, Any]]:
        return [dict(row) for row in self.satellite_dao.list_by_point(point_id)]

    def point_gnss_constellations(self, point_id: int) -> list[dict[str, Any]]:
        return self.satellite_dao.constellation_stats(point_id)

    def point_photos(self, point_id: int) -> list[dict[str, Any]]:
        """点位四周照片（按拍摄顺序，东/南/西/北）；未采集时返回空列表。"""
        rows = self.photo_dao.list_by_point(int(point_id))
        return [dict(row) for row in rows]

    def point_photo_count(self, point_id: int) -> int:
        return self.photo_dao.count_by_point(int(point_id))

    def point_ids(self, project_id: int) -> list[int]:
        return [
            int(row["point_id"])
            for row in self.point_dao.find("project_id = ?", (project_id,), order_by="point_id")
        ]

    # ------------------------------------------------------------------
    # 明细数据（点位详情 / 导出）
    # ------------------------------------------------------------------
    def serving_records(self, point_id: int) -> list[sqlite3.Row]:
        return self.serving_dao.list_by_point(point_id)

    def neighbor_records(self, point_id: int) -> list[sqlite3.Row]:
        return self.neighbor_dao.list_by_point(point_id)

    def performance(self, point_id: int) -> dict[str, Any] | None:
        row = self.performance_dao.get_by_point(point_id)
        return dict(row) if row is not None else None

    def voice_calls(self, point_id: int) -> list[sqlite3.Row]:
        return self.voice_dao.list_by_point(point_id)

    def voice_calls_by_project(
        self, project_id: int, floor: str | None = None
    ) -> list[dict[str, Any]]:
        """结果页 / CSV 用：工程或楼层内全部拨测记录（带楼层与点位名称）。

        返回值刻意保持为普通 ``dict``：CSV/PDF 导出层按 Mapping 使用，
        不能把 ``sqlite3.Row`` 直接泄漏给它们（Row 没有 ``.get()``）。
        """
        sql = """
            SELECT v.*, p.floor, p.point_name, p.location_desc, p.remark,
                   pj.project_no, pj.site_name
              FROM t_voice_call_test v
              JOIN t_sample_point p ON p.point_id = v.point_id
              JOIN t_project pj ON pj.project_id = p.project_id
             WHERE p.project_id = :pid
        """
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor is not None:
            sql += " AND p.floor = :floor"
            params["floor"] = floor
        sql += " ORDER BY p.point_id, v.call_index"
        rows = self.db.query_all(sql, params)
        return [dict(row) for row in rows]

    def performance_by_project(
        self, project_id: int, floor: str | None = None
    ) -> list[dict[str, Any]]:
        """结果页 / CSV 用：工程或楼层内全部性能测试记录（带楼层与点位名称）。"""
        sql = """
            SELECT pf.*, p.floor, p.point_name, p.location_desc, p.remark,
                   pj.project_no, pj.site_name
              FROM t_performance_test pf
              JOIN t_sample_point p ON p.point_id = pf.point_id
              JOIN t_project pj ON pj.project_id = p.project_id
             WHERE p.project_id = :pid
        """
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor is not None:
            sql += " AND p.floor = :floor"
            params["floor"] = floor
        sql += " ORDER BY p.point_id"
        rows = self.db.query_all(sql, params)
        return [dict(row) for row in rows]

    def events(
        self,
        project_id: int,
        event_type: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int | None = None,
    ) -> list[sqlite3.Row]:
        return self.event_dao.list_by_project(
            project_id, event_type=event_type, start_time=start_time, end_time=end_time, limit=limit
        )

    def point_events(self, point_id: int) -> list[sqlite3.Row]:
        return self.event_dao.list_by_point(point_id)

    # ------------------------------------------------------------------
    # 导出
    # ------------------------------------------------------------------
    def export_rows(self, project_id: int, floor: str | None = None) -> list[dict[str, Any]]:
        """导出层入口：每行 = 一个点位（含汇总指标 + 最新定位），列名稳定，便于写 Excel。"""
        sql = """
            SELECT v.*, pj.project_no, pj.site_name, sp.location_desc, sp.remark,
                   g.gnss_latitude, g.gnss_longitude, g.gnss_altitude,
                   g.gnss_accuracy, g.satellite_count, g.gnss_used, g.gnss_fix_time
              FROM v_point_full v
              JOIN t_project pj ON pj.project_id = v.project_id
              JOIN t_sample_point sp ON sp.point_id = v.point_id
              LEFT JOIN v_point_gnss g ON g.point_id = v.point_id
             WHERE v.project_id = :pid
        """
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor is not None:
            sql += " AND v.floor = :floor"
            params["floor"] = floor
        sql += " ORDER BY v.point_id"
        rows = self.db.query_all(sql, params)
        return [dict(row) for row in rows]

    def export_serving_detail(
        self, project_id: int, floor: str | None = None
    ) -> list[dict[str, Any]]:
        """导出明细：点位 + 每条服务小区采样记录。"""
        sql = """
            SELECT pj.project_no, pj.site_name, p.floor, p.point_name,
                   p.location_desc, p.remark, s.*
              FROM t_lte_serving_cell s
              JOIN t_sample_point p ON p.point_id = s.point_id
              JOIN t_project pj ON pj.project_id = p.project_id
             WHERE p.project_id = :pid
        """
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor is not None:
            sql += " AND p.floor = :floor"
            params["floor"] = floor
        sql += " ORDER BY s.point_id, s.sample_time, s.record_id"
        rows = self.db.query_all(sql, params)
        return [dict(row) for row in rows]

    def export_neighbor_detail(
        self, project_id: int, floor: str | None = None
    ) -> list[dict[str, Any]]:
        """导出明细：点位 + 每条邻区测量记录。"""
        sql = """
            SELECT pj.project_no, pj.site_name, p.floor, p.point_name,
                   p.location_desc, p.remark, n.*
              FROM t_lte_neighbor_cell n
              JOIN t_sample_point p ON p.point_id = n.point_id
              JOIN t_project pj ON pj.project_id = p.project_id
             WHERE p.project_id = :pid
        """
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor is not None:
            sql += " AND p.floor = :floor"
            params["floor"] = floor
        sql += " ORDER BY n.point_id, n.sample_time, n.neighbor_id"
        rows = self.db.query_all(sql, params)
        return [dict(row) for row in rows]

    def export_event_detail(
        self, project_id: int, floor: str | None = None
    ) -> list[dict[str, Any]]:
        """导出明细：工程或楼层内的射频异常事件。

        事件的 ``point_id`` 允许为空；指定楼层时只导出能归属到该层点位的事件。
        """
        sql = """
            SELECT pj.project_no, pj.site_name, p.floor, p.point_name,
                   p.location_desc, p.remark, e.*
              FROM t_rf_event e
              JOIN t_project pj ON pj.project_id = e.project_id
              LEFT JOIN t_sample_point p ON p.point_id = e.point_id
             WHERE e.project_id = :pid
        """
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor is not None:
            sql += " AND p.floor = :floor"
            params["floor"] = floor
        sql += " ORDER BY e.event_time, e.event_id"
        rows = self.db.query_all(sql, params)
        return [dict(row) for row in rows]

    def export_gnss_detail(
        self, project_id: int, floor: str | None = None
    ) -> list[dict[str, Any]]:
        """导出明细：点位最新定位（经纬度 / 精度 / 卫星数 / 载噪比）。"""
        sql = """
            SELECT pj.project_no, pj.site_name, p.floor, p.point_name,
                   p.location_desc, p.remark,
                   g.sample_time, g.provider, g.latitude, g.longitude, g.altitude,
                   g.accuracy_h, g.accuracy_v, g.speed, g.bearing,
                   g.satellite_count, g.used_in_fix, g.max_cn0, g.mean_cn0,
                   g.fix_time, g.age_s, g.source
              FROM t_gnss_sample g
              JOIN t_sample_point p ON p.point_id = g.point_id
              JOIN t_project pj ON pj.project_id = p.project_id
             WHERE p.project_id = :pid
        """
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor is not None:
            sql += " AND p.floor = :floor"
            params["floor"] = floor
        sql += " ORDER BY p.point_id, g.sample_time, g.gnss_id"
        return [dict(row) for row in self.db.query_all(sql, params)]

    def export_gnss_satellite_detail(
        self, project_id: int, floor: str | None = None
    ) -> list[dict[str, Any]]:
        """导出明细：每颗卫星一行（星座 / 编号 / 载噪比 / 方位角 / 仰角）。"""
        sql = """
            SELECT pj.project_no, pj.site_name, p.floor, p.point_name,
                   s.constellation, s.svid, s.cn0, s.elevation, s.azimuth, s.used_in_fix,
                   g.sample_time, g.fix_time
              FROM t_gnss_satellite s
              JOIN t_gnss_sample g ON g.gnss_id = s.gnss_id
              JOIN t_sample_point p ON p.point_id = g.point_id
              JOIN t_project pj ON pj.project_id = p.project_id
             WHERE p.project_id = :pid
        """
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor is not None:
            sql += " AND p.floor = :floor"
            params["floor"] = floor
        sql += " ORDER BY p.point_id, s.used_in_fix DESC, s.cn0 DESC, s.sat_id"
        return [dict(row) for row in self.db.query_all(sql, params)]

