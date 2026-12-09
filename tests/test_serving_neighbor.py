"""服务小区 / 邻小区 DAO 与视图测试（全量射频字段、聚合、级联删除）。"""

from __future__ import annotations

import unittest

from db.dao.neighbor_cell_dao import NeighborCellDAO
from db.dao.serving_cell_dao import ServingCellDAO
from db.models import now_text
from tests.db_base import DatabaseTestCase


class ServingNeighborTest(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.project_id = self.create_project()
        self.point_id = self.add_point(self.project_id, "1F", "大堂")
        self.serving = ServingCellDAO(self.db)
        self.neighbor = NeighborCellDAO(self.db)

    def _insert_serving(self, **overrides):
        data = {
            "point_id": self.point_id,
            "sample_time": "2026-01-01 10:00:00",
            "pci": 100,
            "mcc": 460,
            "mnc": "00",
            "ci": 1001,
            "enb_id": 10,
            "earfcn_dl": 1650,
            "band": "B3",
            "rsrp": -85.0,
            "rsrq": -9.0,
            "sinr": 15.0,
            "mac_throughput": 40.0,
        }
        data.update(overrides)
        return self.serving.insert(data)

    def _insert_neighbor(self, **overrides):
        data = {
            "point_id": self.point_id,
            "sample_time": "2026-01-01 10:00:00",
            "pci": 101,
            "earfcn": 1650,
            "rsrp": -95.0,
            "is_same_freq": 1,
            "is_handover_candidate": 0,
        }
        data.update(overrides)
        return self.neighbor.insert(data)

    def test_list_and_latest(self):
        self._insert_serving(sample_time="2026-01-01 10:00:00", rsrp=-90.0)
        self._insert_serving(sample_time="2026-01-01 10:00:05", rsrp=-80.0)
        rows = self.serving.list_by_point(self.point_id)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["rsrp"], -90.0)
        latest = self.serving.latest_by_point(self.point_id)
        self.assertEqual(latest["rsrp"], -80.0)
        self.assertEqual(self.serving.latest_sample_time(self.point_id), "2026-01-01 10:00:05")
        self.assertEqual(self.serving.count_by_point(self.point_id), 2)

    def test_mnc_keeps_leading_zero(self):
        self._insert_serving(mnc="07")
        row = self.serving.latest_by_point(self.point_id)
        self.assertEqual(row["mnc"], "07")
        self.assertIsInstance(row["mnc"], str)

    def test_aggregate_point(self):
        self._insert_serving(rsrp=-90.0, rsrq=-10.0, sinr=10.0, mac_throughput=20.0, tx_power=10.0)
        self._insert_serving(rsrp=-80.0, rsrq=-8.0, sinr=20.0, mac_throughput=40.0, tx_power=20.0)
        stats = self.serving.aggregate_point(self.point_id)
        self.assertEqual(stats["record_cnt"], 2)
        self.assertEqual(stats["rsrp_avg"], -85.0)
        self.assertEqual(stats["rsrp_min"], -90.0)
        self.assertEqual(stats["rsrp_max"], -80.0)
        self.assertEqual(stats["sinr_avg"], 15.0)
        self.assertEqual(stats["dl_throughput_avg"], 30.0)
        self.assertEqual(stats["tx_power_avg"], 15.0)

    def test_aggregate_project_and_distinct_cells(self):
        self._insert_serving()
        other_point = self.add_point(self.project_id, "2F", "楼道")
        self.serving.insert(
            {
                "point_id": other_point,
                "sample_time": now_text(),
                "pci": 100,
                "earfcn_dl": 1650,
                "band": "B3",
                "ci": 1001,
                "enb_id": 10,
                "rsrp": -95.0,
            }
        )
        self.serving.insert(
            {
                "point_id": other_point,
                "sample_time": now_text(),
                "pci": 200,
                "earfcn_dl": 37900,
                "band": "B41",
                "ci": 2002,
                "enb_id": 20,
                "rsrp": -100.0,
            }
        )
        aggregate = self.serving.aggregate_project(self.project_id)
        self.assertEqual(aggregate["record_cnt"], 3)
        cells = self.serving.distinct_cells(self.project_id)
        self.assertEqual(len(cells), 2)
        self.assertEqual(cells[0]["sample_cnt"], 2)

    def test_neighbor_queries(self):
        self._insert_neighbor(pci=101, is_handover_candidate=1, rsrp=-95.0)
        self._insert_neighbor(pci=250, earfcn=37900, rsrp=-105.0, is_same_freq=0)
        self.assertEqual(len(self.neighbor.list_by_point(self.point_id)), 2)
        candidates = self.neighbor.handover_candidates(self.point_id)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["pci"], 101)

        stats = self.neighbor.freq_stats(self.point_id)
        self.assertEqual(stats["same_freq_cnt"], 1)
        self.assertEqual(stats["diff_freq_cnt"], 1)
        self.assertEqual(stats["handover_cnt"], 1)

        by_pci = self.neighbor.avg_rsrp_by_pci(self.point_id)
        self.assertEqual(len(by_pci), 2)
        self.assertEqual(by_pci[0]["pci"], 101)
        self.assertEqual(by_pci[0]["rsrp_avg"], -95.0)

    def test_neighbor_sample_time_filter(self):
        self._insert_neighbor(sample_time="2026-01-01 10:00:00")
        self._insert_neighbor(sample_time="2026-01-01 10:00:05", pci=102)
        rows = self.neighbor.list_by_point(self.point_id, sample_time="2026-01-01 10:00:05")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pci"], 102)
        self.assertEqual(self.neighbor.latest_sample_time(self.point_id), "2026-01-01 10:00:05")

    def test_delete_by_point(self):
        self._insert_serving()
        self._insert_neighbor()
        self.assertEqual(self.serving.delete_by_point(self.point_id), 1)
        self.assertEqual(self.neighbor.delete_by_point(self.point_id), 1)
        self.assertEqual(self.serving.count_by_point(self.point_id), 0)
        self.assertEqual(self.neighbor.count_by_point(self.point_id), 0)

    def test_view_point_serving_summary(self):
        self._insert_serving()
        row = self.db.query_one(
            "SELECT * FROM v_point_serving_summary WHERE point_id = ?", (self.point_id,)
        )
        self.assertEqual(row["serving_sample_cnt"], 1)
        self.assertEqual(row["rsrp_avg"], -85.0)
        self.assertEqual(row["last_sample_time"], "2026-01-01 10:00:00")


if __name__ == "__main__":
    unittest.main()
