"""GNSS 定位表 t_gnss_sample 与卫星表 t_gnss_satellite 的 DAO。

保存口径：
    * 一个采样点一次采集只保留一条最新定位（由 SampleResultService 覆盖写）；
    * 卫星列表随定位记录一起写入，删定位记录时由外键级联删除；
    * 没有定位（室内 / 未开 GPS / 未授权）时两表都不写，界面显示「未采集」。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from db.dao.base_dao import BaseDAO
from db.models import GnssSample, GnssSatellite


class GnssSampleDAO(BaseDAO):
    table = "t_gnss_sample"
    pk = "gnss_id"
    columns = (
        "gnss_id",
        "point_id",
        "sample_time",
        "provider",
        "latitude",
        "longitude",
        "altitude",
        "accuracy_h",
        "accuracy_v",
        "speed",
        "bearing",
        "satellite_count",
        "used_in_fix",
        "max_cn0",
        "mean_cn0",
        "fix_time",
        "age_s",
        "source",
        "raw_json",
    )
    model_cls = GnssSample

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_point(self, point_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_gnss_sample WHERE point_id = ? ORDER BY sample_time, gnss_id",
            (point_id,),
        )

    def latest_by_point(self, point_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_gnss_sample WHERE point_id = ? "
            "ORDER BY sample_time DESC, gnss_id DESC LIMIT 1",
            (point_id,),
        )

    def count_by_point(self, point_id: int) -> int:
        return self.count("point_id = ?", (point_id,))

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def delete_by_point(self, point_id: int) -> int:
        return self.delete_where("point_id = ?", (point_id,))


class GnssSatelliteDAO(BaseDAO):
    table = "t_gnss_satellite"
    pk = "sat_id"
    columns = (
        "sat_id",
        "gnss_id",
        "constellation",
        "svid",
        "cn0",
        "elevation",
        "azimuth",
        "used_in_fix",
        "raw_json",
    )
    model_cls = GnssSatellite

    def list_by_gnss(self, gnss_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_gnss_satellite WHERE gnss_id = ? "
            "ORDER BY used_in_fix DESC, cn0 DESC, sat_id",
            (gnss_id,),
        )

    def list_by_point(self, point_id: int) -> list[sqlite3.Row]:
        """点位上最新定位的卫星列表（界面「卫星定位」页签用）。"""
        return self.db.query_all(
            """
            SELECT s.*, g.point_id, g.sample_time
              FROM t_gnss_satellite s
              JOIN t_gnss_sample g ON g.gnss_id = s.gnss_id
             WHERE g.gnss_id = (
                   SELECT gnss_id FROM t_gnss_sample
                    WHERE point_id = ?
                    ORDER BY sample_time DESC, gnss_id DESC LIMIT 1)
             ORDER BY s.used_in_fix DESC, s.cn0 DESC, s.sat_id
            """,
            (point_id,),
        )

    def delete_by_gnss(self, gnss_id: int) -> int:
        return self.delete_where("gnss_id = ?", (gnss_id,))

    def count_by_gnss(self, gnss_id: int) -> int:
        return self.count("gnss_id = ?", (gnss_id,))

    def constellation_stats(self, point_id: int) -> list[dict[str, Any]]:
        """按星座统计卫星数与最强/平均载噪比（结果页汇总用）。"""
        rows = self.db.query_all(
            """
            SELECT s.constellation,
                   COUNT(*)                 AS sat_cnt,
                   SUM(s.used_in_fix)       AS used_cnt,
                   ROUND(MAX(s.cn0), 1)     AS max_cn0,
                   ROUND(AVG(s.cn0), 1)     AS mean_cn0
              FROM t_gnss_satellite s
              JOIN t_gnss_sample g ON g.gnss_id = s.gnss_id
             WHERE g.gnss_id = (
                   SELECT gnss_id FROM t_gnss_sample
                    WHERE point_id = ?
                    ORDER BY sample_time DESC, gnss_id DESC LIMIT 1)
             GROUP BY s.constellation
             ORDER BY sat_cnt DESC, s.constellation
            """,
            (point_id,),
        )
        return [dict(row) for row in rows]
