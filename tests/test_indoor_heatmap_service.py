"""室内热力图服务测试：图层发现、按点位聚合、IDW 网格、GPS/标记回退。"""

from __future__ import annotations

import unittest

from services.indoor_heatmap_service import HeatmapError, IndoorHeatmapService
from tests.db_base import DatabaseTestCase
from tests.indoor_fixtures import IndoorFixture


class IndoorHeatmapServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fixture = IndoorFixture(self.db, self.project_service, point_count=6)
        self.service = IndoorHeatmapService(self.db)
        self.corners = [(10.0, 10.0), (389.0, 10.0), (10.0, 289.0), (389.0, 289.0)]
        for index, pixel in enumerate(self.corners):
            self.fixture.add_anchor(index, pixel, rsrp=-80.0 - index)
        self.fixture.calibration.calibrate(self.fixture.map_id)
        # 第 5 个点：不同频段/小区/基站，用于验证图层筛选。
        self.fixture.place_marker(4, (200.0, 150.0))
        self.fixture.add_trace(
            4,
            (200.0, 150.0),
            rsrp=-100.0,
            pci=43,
            ci=200,
            enb_id=2000,
            earfcn=100,
            band="B1",
            sample_time="2026-12-09 10:01:00",
        )
        # 第 6 个点：只有标记、没有 GPS，验证回退坐标。
        self.fixture.place_marker(5, (300.0, 75.0))
        self.fixture.add_trace(
            5,
            lat=None,
            lon=None,
            rsrp=-90.0,
            pci=42,
            ci=999,
            enb_id=1000,
            sample_time="2026-12-09 10:01:01",
        )

    # ------------------------------------------------------------------
    def test_list_layers_groups_band_cell_site(self) -> None:
        layers = self.service.list_layers(self.fixture.project_id, self.fixture.map_id)
        keys = {item.key: item for item in layers}
        self.assertIn("all", keys)
        self.assertIn("band|B3|1300", keys)
        self.assertIn("band|B1|100", keys)
        self.assertIn("cell|42|100|1300", keys)
        self.assertIn("cell|43|200|100", keys)
        self.assertIn("site|1000", keys)
        self.assertIn("site|2000", keys)
        self.assertEqual(keys["all"].sample_count, 6)
        self.assertEqual(keys["band|B3|1300"].sample_count, 5)
        self.assertEqual(keys["site|2000"].sample_count, 1)
        self.assertEqual(keys["cell|43|200|100"].label, "PCI 43 · CI 200 · EARFCN 100")

    def test_build_heatmap_aggregates_and_covers_grid(self) -> None:
        data = self.service.build_heatmap(
            self.fixture.project_id,
            self.fixture.map_id,
            "all",
            "rsrp",
        )
        self.assertEqual(data.point_count, 6)
        self.assertEqual(data.sample_count, 6)
        self.assertGreater(data.covered_cells, 0)
        self.assertLessEqual(data.grid_width, 128)
        self.assertLessEqual(data.grid_height, 128)
        self.assertIsNotNone(data.value_min)
        self.assertIsNotNone(data.value_max)
        self.assertLessEqual(data.value_min or 0, -100.0)
        self.assertGreaterEqual(data.unmapped_count, 1)  # 第 6 个点用标记回退
        self.assertEqual(data.calibration_quality, "良好")
        self.assertTrue(any(line.startswith("图层：") for line in data.metadata_lines()))

    def test_filter_band_cell_and_site(self) -> None:
        band = self.service.build_heatmap(
            self.fixture.project_id, self.fixture.map_id, "band|B1|100", "rsrp"
        )
        self.assertEqual(band.point_count, 1)
        self.assertEqual(band.sample_count, 1)
        self.assertAlmostEqual(band.nodes[0].value, -100.0)

        cell = self.service.build_heatmap(
            self.fixture.project_id, self.fixture.map_id, "cell|42|100|1300", "rsrp"
        )
        self.assertEqual(cell.point_count, 1)
        self.assertEqual(cell.sample_count, 1)

        site = self.service.build_heatmap(
            self.fixture.project_id, self.fixture.map_id, "site|2000", "rsrp"
        )
        self.assertEqual(site.point_count, 1)
        self.assertEqual(site.sample_count, 1)

    def test_metric_and_validation(self) -> None:
        data = self.service.build_heatmap(
            self.fixture.project_id, self.fixture.map_id, "all", "sinr"
        )
        self.assertEqual(data.metric_label, "SINR")
        self.assertEqual(data.unit, "dB")
        with self.assertRaises(HeatmapError):
            self.service.build_heatmap(
                self.fixture.project_id, self.fixture.map_id, "all", "unknown"
            )
        with self.assertRaises(HeatmapError):
            self.service.build_heatmap(
                self.fixture.project_id, self.fixture.map_id, "band|NOPE|1", "rsrp"
            )

    def test_scan_samples_join_heatmap_without_counting_points(self) -> None:
        self.fixture.add_scan((120.0, 90.0), rsrp=-70.0)
        self.fixture.add_scan((220.0, 190.0), rsrp=-72.0)
        self.fixture.add_scan((300.0, 120.0), rsrp=-74.0, band="B1", earfcn=100)

        data = self.service.build_heatmap(
            self.fixture.project_id, self.fixture.map_id, "all", "rsrp"
        )
        self.assertEqual(data.point_count, 6)
        self.assertEqual(data.point_sample_count, 6)
        self.assertEqual(data.scan_sample_count, 3)
        self.assertEqual(data.scan_node_count, 3)
        self.assertEqual(data.sample_count, 9)
        self.assertEqual(
            sum(1 for node in data.nodes if node.source == "scan"), 3
        )

        without = self.service.build_heatmap(
            self.fixture.project_id,
            self.fixture.map_id,
            "all",
            "rsrp",
            include_scan=False,
        )
        self.assertEqual(without.scan_sample_count, 0)
        self.assertEqual(without.sample_count, 6)

        layers = {
            item.key: item
            for item in self.service.list_layers(
                self.fixture.project_id, self.fixture.map_id
            )
        }
        self.assertEqual(layers["all"].sample_count, 9)
        self.assertEqual(layers["all"].scan_count, 3)
        self.assertEqual(layers["band|B3|1300"].scan_count, 2)
        self.assertEqual(layers["band|B1|100"].scan_count, 1)

    def test_scan_samples_are_binned_to_keep_idw_small(self) -> None:
        for index in range(120):
            self.fixture.add_scan(
                (200.0, 150.0),
                rsrp=-100.0 + float(index % 10),
                sample_time=f"2026-12-09 12:00:{index % 60:02d}",
            )
        data = self.service.build_heatmap(
            self.fixture.project_id, self.fixture.map_id, "all", "rsrp"
        )
        self.assertEqual(data.scan_sample_count, 120)
        self.assertEqual(data.scan_node_count, 1)
        scan_node = next(node for node in data.nodes if node.source == "scan")
        self.assertEqual(scan_node.sample_count, 120)
        self.assertAlmostEqual(scan_node.x_norm, 200.0 / 399.0, places=3)
        self.assertAlmostEqual(scan_node.y_norm, 150.0 / 299.0, places=3)

    def test_only_scan_data_and_offmap_count(self) -> None:
        fixture = IndoorFixture(
            self.db,
            self.project_service,
            point_count=4,
            project_no="P-INDOOR-SCANONLY",
        )
        corners = [(10.0, 10.0), (389.0, 10.0), (10.0, 289.0), (389.0, 289.0)]
        for index, pixel in enumerate(corners):
            fixture.add_anchor(index, pixel)
        fixture.calibration.calibrate(fixture.map_id)
        self.db.execute(
            "DELETE FROM t_sample_trace WHERE project_id = ?", (fixture.project_id,)
        )
        fixture.add_scan((120.0, 90.0), rsrp=-70.0)
        fixture.add_scan((300.0, 200.0), rsrp=-85.0)
        fixture.add_scan((-50.0, -50.0), rsrp=-90.0)

        data = IndoorHeatmapService(self.db).build_heatmap(
            fixture.project_id, fixture.map_id, "all", "rsrp"
        )
        self.assertEqual(data.point_count, 0)
        self.assertEqual(data.point_sample_count, 0)
        self.assertEqual(data.scan_sample_count, 2)
        self.assertEqual(data.scan_offmap_count, 1)
        self.assertEqual(data.sample_count, 2)
        self.assertIn("扫图", data.metadata_lines()[1])

    def test_uncalibrated_map_raises(self) -> None:
        fixture = IndoorFixture(
            self.db,
            self.project_service,
            point_count=3,
            project_no="P-INDOOR-NOCAL",
        )
        with self.assertRaises(HeatmapError) as ctx:
            IndoorHeatmapService(self.db).build_heatmap(
                fixture.project_id, fixture.map_id, "all", "rsrp"
            )
        self.assertIn("配准", str(ctx.exception))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
