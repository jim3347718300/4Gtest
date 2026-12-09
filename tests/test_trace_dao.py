"""v5 数据层测试：会话/轨迹/工参/邻区/地理源的 DAO 与视图。"""

from __future__ import annotations

import unittest

from db.dao.geo_source_dao import GeoSourceDAO
from db.dao.rf_event_dao import RfEventDAO
from db.dao.sample_trace_dao import SampleTraceDAO
from db.dao.site_cell_dao import SiteCellDAO
from db.dao.test_session_dao import TestSessionDAO
from db.dao.trace_neighbor_dao import CellNeighborDAO
from tests.db_base import DatabaseTestCase


class TraceDaoTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.create_project("P-V5")
        self.point_id = self.add_point(self.project_id, "1F", "大厅")
        self.session_dao = TestSessionDAO(self.db)
        self.trace_dao = SampleTraceDAO(self.db)
        self.site_dao = SiteCellDAO(self.db)
        self.neighbor_dao = CellNeighborDAO(self.db)
        self.geo_dao = GeoSourceDAO(self.db)

    # ------------------------------------------------------------------
    # 会话 + 轨迹
    # ------------------------------------------------------------------
    def test_session_trace_lifecycle_and_view(self) -> None:
        session_id = self.session_dao.create(
            self.project_id,
            "第一轮",
            "2026-12-09 09:00:00",
        )
        self.assertEqual(self.session_dao.latest_running(self.project_id)["session_id"], session_id)

        inserted = self.trace_dao.bulk_insert(
            [
                {
                    "session_id": session_id,
                    "project_id": self.project_id,
                    "point_id": self.point_id,
                    "sample_time": "2026-12-09 09:00:01",
                    "source": "adb",
                    "rsrp": -90.0,
                    "sinr": 10.0,
                    "pci": 42,
                    "latitude": 30.1,
                    "longitude": 120.2,
                },
                {
                    "session_id": session_id,
                    "project_id": self.project_id,
                    "point_id": self.point_id,
                    "sample_time": "2026-12-09 09:00:02",
                    "source": "adb",
                    "rsrp": -80.0,
                    "sinr": 20.0,
                    "pci": 42,
                    "latitude": 30.1001,
                    "longitude": 120.2001,
                },
            ]
        )
        self.assertEqual(inserted, 2)
        self.assertEqual(self.trace_dao.count_by_session(session_id), 2)
        self.assertEqual(self.trace_dao.sync_session_count(session_id), 2)

        summary = self.session_dao.summary(session_id)
        assert summary is not None
        self.assertEqual(summary["trace_count"], 2)
        self.assertEqual(summary["point_count"], 1)
        self.assertAlmostEqual(summary["rsrp_avg"], -85.0)
        self.assertEqual(self.session_dao.get(session_id)["sample_count"], 2)

        latest = self.trace_dao.latest_by_session(session_id)
        assert latest is not None
        self.assertEqual(latest["sample_time"], "2026-12-09 09:00:02")

        # 删除点位只把轨迹的 point_id 置空，历史轨迹保留
        self.db.execute("DELETE FROM t_sample_point WHERE point_id = ?", (self.point_id,))
        self.assertEqual(self.trace_dao.count_by_session(session_id), 2)
        self.assertIsNone(
            self.db.query_scalar(
                "SELECT point_id FROM t_sample_trace WHERE trace_id = ?",
                (int(latest["trace_id"]),),
            )
        )

        # 删除会话级联删除轨迹
        self.assertEqual(self.session_dao.delete(session_id), 1)
        self.assertEqual(self.trace_dao.count_by_session(session_id), 0)

    def test_session_finish_sets_end_time(self) -> None:
        session_id = self.session_dao.create(
            self.project_id, "第二轮", "2026-12-09 10:00:00"
        )
        self.session_dao.finish(session_id, end_time="2026-12-09 10:30:00")
        row = self.session_dao.get(session_id)
        assert row is not None
        self.assertEqual(row["status"], "finished")
        self.assertEqual(row["end_time"], "2026-12-09 10:30:00")
        self.assertIsNone(self.session_dao.latest_running(self.project_id))

    def test_rf_event_can_bind_session(self) -> None:
        session_id = self.session_dao.create(
            self.project_id, "事件会话", "2026-12-09 11:00:00"
        )
        event_id = RfEventDAO(self.db).insert(
            {
                "project_id": self.project_id,
                "point_id": self.point_id,
                "event_time": "2026-12-09 11:01:00",
                "event_type": "weak_coverage",
                "session_id": session_id,
            }
        )
        self.assertEqual(
            self.db.query_scalar(
                "SELECT session_id FROM t_rf_event WHERE event_id = ?", (event_id,)
            ),
            session_id,
        )

    # ------------------------------------------------------------------
    # 工参 + 邻区
    # ------------------------------------------------------------------
    def test_site_cell_upsert_and_neighbor_replace(self) -> None:
        data = {
            "project_id": self.project_id,
            "site_name": "A 站",
            "cell_name": "A-1",
            "pci": 42,
            "ci": 123456,
            "earfcn": 39148,
            "band": "B40",
            "latitude": 30.1,
            "longitude": 120.2,
        }
        self.assertEqual(self.site_dao.upsert_cell(data), 1)
        data["cell_name"] = "A-1（改名）"
        self.assertEqual(self.site_dao.upsert_cell(data), 1)
        self.assertEqual(self.site_dao.count_by_project(self.project_id), 1)
        cell = self.site_dao.get_by_identity(self.project_id, 42, 123456)
        assert cell is not None
        self.assertEqual(cell["cell_name"], "A-1（改名）")
        cell_id = int(cell["site_cell_id"])

        replaced = self.neighbor_dao.replace_for_cell(
            cell_id,
            [
                {"neighbor_pci": 43, "neighbor_earfcn": 39148, "neighbor_band": "B40"},
                {"neighbor_pci": 44, "neighbor_earfcn": 38950, "neighbor_band": "B39"},
            ],
        )
        self.assertEqual(replaced, 2)
        detail = self.db.query_one(
            "SELECT * FROM v_site_cell_detail WHERE site_cell_id = ?", (cell_id,)
        )
        assert detail is not None
        self.assertEqual(detail["neighbor_count"], 2)

        self.assertEqual(
            self.neighbor_dao.replace_for_cell(
                cell_id,
                [{"neighbor_pci": 45, "neighbor_earfcn": 39148}],
            ),
            1,
        )
        self.assertEqual(self.neighbor_dao.count_by_cell(cell_id), 1)

        # 删除小区级联删除邻区
        self.site_dao.delete(cell_id)
        self.assertEqual(self.neighbor_dao.count_by_cell(cell_id), 0)

    # ------------------------------------------------------------------
    # 地理源
    # ------------------------------------------------------------------
    def test_geo_source_upsert_and_list(self) -> None:
        data = {
            "project_id": self.project_id,
            "source_name": "园区底图",
            "source_kind": "gcj02",
            "file_path": "maps/site.png",
        }
        self.assertEqual(self.geo_dao.upsert_source(data), 1)
        data["source_kind"] = "wgs84"
        self.assertEqual(self.geo_dao.upsert_source(data), 1)
        self.assertEqual(self.geo_dao.count_by_project(self.project_id), 1)
        rows = self.geo_dao.list_by_project(self.project_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_kind"], "wgs84")
        self.assertEqual(
            self.geo_dao.get_by_name(self.project_id, "园区底图")["geo_id"],
            rows[0]["geo_id"],
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
