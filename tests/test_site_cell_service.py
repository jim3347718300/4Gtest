"""工参 / 工参邻区服务测试（schema v5）。"""

from __future__ import annotations

import unittest

from db.dao.trace_neighbor_dao import CellNeighborDAO
from services.site_cell_service import SiteCellService
from tests.db_base import DatabaseTestCase


class SiteCellServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.create_project("P-SITE")
        self.other_project = self.create_project("P-SITE-OTHER")
        self.service = SiteCellService(self.db)
        self.data = {
            "site_name": "A 站",
            "cell_name": "A-1",
            "pci": 42,
            "ci": 139814401,
            "enb_id": 546150,
            "tac": 5941,
            "earfcn": 1300,
            "band": "B3",
            "bandwidth": 15.0,
            "latitude": 30.123456,
            "longitude": 120.123456,
            "address": "园区 1 号楼",
        }

    def test_save_update_and_search(self) -> None:
        cell_id = self.service.save_cell(self.project_id, self.data)
        self.assertGreater(cell_id, 0)
        self.assertEqual(self.service.count_cells(self.project_id), 1)
        row = self.service.require_cell(cell_id)
        self.assertEqual(row["site_name"], "A 站")
        self.assertEqual(row["pci"], 42)
        self.assertAlmostEqual(row["latitude"], 30.123456)

        self.data["cell_name"] = "A-1（改名）"
        self.data["remark"] = "复测"
        self.assertEqual(self.service.save_cell(self.project_id, self.data), cell_id)
        self.assertEqual(self.service.count_cells(self.project_id), 1)
        updated = self.service.require_cell(cell_id)
        self.assertEqual(updated["cell_name"], "A-1（改名）")
        self.assertEqual(updated["remark"], "复测")

        self.assertEqual(len(self.service.list_cells(self.project_id, "改名")), 1)
        self.assertEqual(len(self.service.list_cells(self.project_id, "139814")), 1)
        self.assertEqual(self.service.list_cells(self.project_id, "不存在"), [])

        # 显式按 site_cell_id 更新
        self.data["cell_name"] = "A-1（二改）"
        self.assertEqual(
            self.service.save_cell(self.project_id, self.data, site_cell_id=cell_id),
            cell_id,
        )
        self.assertEqual(self.service.require_cell(cell_id)["cell_name"], "A-1（二改）")

    def test_save_rejects_invalid_fields(self) -> None:
        cases = [
            ({**self.data, "pci": 504}, "pci"),
            ({**self.data, "ci": None}, "ci"),
            ({**self.data, "latitude": 91.0}, "latitude"),
            ({**self.data, "longitude": -181.0}, "longitude"),
            ({**self.data, "bandwidth": 0}, "bandwidth"),
        ]
        for index, (data, _field) in enumerate(cases):
            with self.subTest(index=index):
                with self.assertRaises(ValueError):
                    self.service.save_cell(self.project_id, data)

    def test_update_rejects_other_project_cell(self) -> None:
        other_id = self.service.save_cell(self.other_project, self.data)
        with self.assertRaises(ValueError):
            self.service.save_cell(self.project_id, self.data, site_cell_id=other_id)

    def test_replace_neighbors_dedup_and_clear(self) -> None:
        cell_id = self.service.save_cell(self.project_id, self.data)
        rows = [
            {"neighbor_pci": 43, "neighbor_earfcn": 1300, "neighbor_band": "B3"},
            {"neighbor_pci": 44, "neighbor_earfcn": 38950, "neighbor_ci": 1001},
        ]
        self.assertEqual(self.service.replace_neighbors(cell_id, rows), 2)
        neighbors = self.service.list_neighbors(cell_id)
        self.assertEqual([row["neighbor_pci"] for row in neighbors], [43, 44])
        self.assertEqual(neighbors[0]["neighbor_earfcn"], 1300)

        with self.assertRaises(ValueError):
            self.service.replace_neighbors(
                cell_id,
                [
                    {"neighbor_pci": 45, "neighbor_earfcn": 1300},
                    {"neighbor_pci": 45, "neighbor_earfcn": 1300},
                ],
            )
        # 校验失败不能清掉旧邻区
        self.assertEqual(len(self.service.list_neighbors(cell_id)), 2)

        self.assertEqual(self.service.replace_neighbors(cell_id, []), 0)
        self.assertEqual(self.service.list_neighbors(cell_id), [])

    def test_delete_cell_cascades_neighbors(self) -> None:
        cell_id = self.service.save_cell(self.project_id, self.data)
        self.service.replace_neighbors(
            cell_id,
            [{"neighbor_pci": 43, "neighbor_earfcn": 1300}],
        )
        self.assertEqual(CellNeighborDAO(self.db).count_by_cell(cell_id), 1)
        self.assertEqual(self.service.delete_cell(cell_id), 1)
        self.assertEqual(CellNeighborDAO(self.db).count_by_cell(cell_id), 0)
        with self.assertRaises(Exception):
            self.service.delete_cell(cell_id)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
