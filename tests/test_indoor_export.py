"""室内热力图导出测试：透明叠加、底图合成、PNG + 多页 PDF。"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:  # pragma: no cover - 环境相关
    from PyQt5.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    QApplication = None  # type: ignore[assignment]

from gui.indoor_export_dialog import IndoorExportDialog
from gui.indoor_heatmap_renderer import (
    heatmap_legend_image,
    heatmap_overlay_image,
    render_combined_image,
)
from services.indoor_heatmap_service import IndoorHeatmapService
from services.query_service import QueryService
from tests.db_base import DatabaseTestCase
from tests.indoor_fixtures import IndoorFixture
from tests.map_fixtures import PNG_MAGIC


@unittest.skipUnless(QApplication is not None, "PyQt5 未安装，跳过热力图导出测试")
class IndoorExportTest(DatabaseTestCase):
    app: "QApplication"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.app = QApplication.instance() or QApplication([])  # type: ignore[misc]

    def setUp(self) -> None:
        super().setUp()
        self.fixture = IndoorFixture(self.db, self.project_service, point_count=5)
        corners = [(10.0, 10.0), (389.0, 10.0), (10.0, 289.0), (389.0, 289.0)]
        for index, pixel in enumerate(corners):
            self.fixture.add_anchor(index, pixel, rsrp=-80.0 - index)
        self.fixture.calibration.calibrate(self.fixture.map_id)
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
        self.fixture.add_scan(
            (260.0, 180.0),
            rsrp=-72.0,
            pci=44,
            ci=300,
            enb_id=3000,
            earfcn=100,
            band="B1",
            sample_time="2026-12-09 10:02:00",
        )
        self.service = IndoorHeatmapService(self.db)
        self.data = self.service.build_heatmap(
            self.fixture.project_id, self.fixture.map_id, "all", "rsrp"
        )
        self.context = SimpleNamespace(
            project_service=self.project_service,
            map_service=self.fixture.map_service,
            indoor_heatmap_service=self.service,
            query_service=QueryService(self.db),
            settings=None,
        )

    # ------------------------------------------------------------------
    def test_renderer_creates_overlay_and_transparent_export(self) -> None:
        overlay = heatmap_overlay_image(self.data)
        self.assertEqual((overlay.width(), overlay.height()), (400, 300))
        self.assertTrue(overlay.hasAlphaChannel())
        self.assertEqual(self.data.scan_sample_count, 1)
        without_scan = self.service.build_heatmap(
            self.fixture.project_id,
            self.fixture.map_id,
            "all",
            "rsrp",
            include_scan=False,
        )
        self.assertEqual(without_scan.scan_sample_count, 0)
        legend = heatmap_legend_image(self.data)
        self.assertGreaterEqual(legend.width(), 180)

        full = render_combined_image(
            None,
            self.data,
            include_base=True,
            title="测试",
            metadata=self.data.metadata_lines(),
        )
        self.assertGreater(full.height(), self.data.image_height)
        transparent = render_combined_image(None, self.data, include_base=False)
        self.assertEqual(
            (transparent.width(), transparent.height()),
            (self.data.image_width, self.data.image_height),
        )
        target = Path(self._tmp_dir.name) / "transparent.png"
        self.assertTrue(transparent.save(str(target), "PNG"))
        self.assertTrue(target.read_bytes().startswith(PNG_MAGIC))

    def test_dialog_exports_png_batch_and_pdf(self) -> None:
        dialog = IndoorExportDialog(
            self.context,
            self.fixture.project_id,
            self.fixture.map_id,
            current_layer="all",
            metric="rsrp",
        )
        self.addCleanup(dialog.deleteLater)
        self.assertTrue(dialog.scan_check.isChecked())
        dialog._set_all(True)
        dialog.directory_edit.setText(self._tmp_dir.name)
        dialog.marker_check.setChecked(True)
        with patch("gui.indoor_export_dialog.show_error") as errors:
            dialog._run()
            self.assertTrue(dialog.runner.wait(15000))
            self.app.processEvents()
        self.assertFalse(errors.called, errors.call_args)
        self.assertIsNotNone(dialog.exported_dir)
        assert dialog.exported_dir is not None
        self.assertTrue(dialog.exported_dir.is_dir())
        png_files = [path for path in dialog.exported_files if path.suffix.lower() == ".png"]
        pdf_files = [path for path in dialog.exported_files if path.suffix.lower() == ".pdf"]
        self.assertGreaterEqual(len(png_files), 2)
        self.assertEqual(len(pdf_files), 1)
        for path in png_files:
            self.assertTrue(path.is_file())
            self.assertTrue(path.read_bytes().startswith(PNG_MAGIC))
        self.assertGreater(pdf_files[0].stat().st_size, 0)
        self.assertIn("室内热力图", str(dialog.exported_dir.name))

    def test_export_center_pdf_appends_heatmap_pages(self) -> None:
        """导出中心 PDF：点位报告后自动附热力图，且底图/色阶资源生效。"""
        from gui.export_center import _heatmap_pages, _run_pdf

        pages = _heatmap_pages(self.context, self.fixture.project_id, None)
        self.assertTrue(pages)
        self.assertGreaterEqual(len(pages), 1)
        self.assertFalse(pages[0].image.isNull())
        self.assertGreater(pages[0].image.width(), 0)
        self.assertIn("RSRP", pages[0].title)

        pdf_path = Path(self._tmp_dir.name) / "center-report.pdf"
        exported = _run_pdf(self.context, self.fixture.project_id, None, pdf_path)
        self.assertGreater(exported, 0)
        self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF"))
        self.assertGreater(pdf_path.stat().st_size, 5000)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
