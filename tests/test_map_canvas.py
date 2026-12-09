"""地图画布单测：坐标换算、标记增删、缩放与点击信号。"""

from __future__ import annotations

import unittest

from gui.map_canvas import MAX_SCALE, MapCanvas, MarkerVisual

try:  # pragma: no cover - 环境相关
    from PyQt5.QtCore import QPointF
    from PyQt5.QtGui import QColor, QImage
    from PyQt5.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    QApplication = None  # type: ignore[assignment]


@unittest.skipUnless(QApplication is not None, "PyQt5 未安装，跳过画布测试")
class MapCanvasTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])  # type: ignore[misc]

    def setUp(self) -> None:
        self.canvas = MapCanvas()
        self.canvas.resize(400, 300)
        image = QImage(400, 200, QImage.Format_RGB32)
        image.fill(QColor("#ffffff"))
        self.canvas.set_map(image)

    def tearDown(self) -> None:
        self.canvas.deleteLater()
        self.app.processEvents()

    # ------------------------------------------------------------------
    def test_coordinate_round_trip(self) -> None:
        x, y = self.canvas.to_norm(QPointF(100, 50))
        self.assertAlmostEqual(x, 0.25)
        self.assertAlmostEqual(y, 0.25)
        point = self.canvas.to_scene(0.25, 0.25)
        self.assertAlmostEqual(point.x(), 100)
        self.assertAlmostEqual(point.y(), 50)
        # 越界输入被夹到 0~1 / 图片边界
        self.assertEqual(self.canvas.to_norm(QPointF(-50, 500)), (0.0, 1.0))
        self.assertEqual(self.canvas.to_scene(2.0, -1.0), QPointF(400, 0))

    def test_set_markers_and_positions(self) -> None:
        self.canvas.set_markers(
            [
                MarkerVisual(1, "窗口", 0.1, 0.2),
                MarkerVisual(2, "中厅", 0.6, 0.7, color="#b91c1c"),
            ]
        )
        self.assertEqual(self.canvas.marker_count, 2)
        position = self.canvas.marker_position(1)
        self.assertIsNotNone(position)
        assert position is not None
        self.assertAlmostEqual(position[0], 0.1)
        self.assertAlmostEqual(position[1], 0.2)
        self.assertIsNone(self.canvas.marker_position(99))
        self.assertTrue(self.canvas.select_marker(2))
        self.assertTrue(self.canvas.center_on_marker(1))
        self.assertFalse(self.canvas.center_on_marker(99))
        self.canvas.clear_markers()
        self.assertEqual(self.canvas.marker_count, 0)

    def test_zoom_and_fit(self) -> None:
        self.canvas.fit_to_window()
        base = self.canvas.transform().m11()
        self.assertGreater(base, 0)
        self.canvas.zoom_in()
        self.assertGreater(self.canvas.transform().m11(), base)
        self.canvas.zoom_out()
        self.assertAlmostEqual(self.canvas.transform().m11(), base, places=6)
        for _ in range(200):
            self.canvas.zoom_in()
        self.assertLessEqual(self.canvas.transform().m11(), MAX_SCALE)

    def test_map_click_signal(self) -> None:
        received: list[tuple[float, float]] = []
        self.canvas.map_clicked.connect(lambda x, y: received.append((x, y)))
        self.canvas._emit_map_click(QPointF(200, 100))
        self.assertEqual(len(received), 1)
        self.assertAlmostEqual(received[0][0], 0.5)
        self.assertAlmostEqual(received[0][1], 0.5)

    def test_overlay_and_path_layers(self) -> None:
        overlay = QImage(400, 200, QImage.Format_ARGB32)
        overlay.fill(QColor(255, 0, 0, 120))
        self.canvas.set_overlay(overlay, opacity=0.8)
        self.assertTrue(self.canvas.has_overlay)
        self.canvas.set_overlay_opacity(0.4)
        self.canvas.set_path([(0.1, 0.1), (0.5, 0.5), (0.9, 0.2)])
        self.assertTrue(self.canvas.has_path)
        self.canvas.set_markers([MarkerVisual(1, "窗口", 0.5, 0.5)])
        self.assertEqual(self.canvas.marker_count, 1)
        # 标记 z=10，热力图 z=1，路径 z=2；清空底图时临时层一并清理。
        self.canvas.set_map(None)
        self.assertFalse(self.canvas.has_overlay)
        self.assertFalse(self.canvas.has_path)

    def test_clear_map(self) -> None:
        self.canvas.set_map(None)
        self.assertFalse(self.canvas.has_image)
        self.assertEqual(self.canvas.marker_count, 0)
        self.assertEqual(self.canvas.to_norm(QPointF(10, 10)), (0.0, 0.0))

    def test_place_mode_toggle(self) -> None:
        self.canvas.set_place_mode(True)
        self.assertTrue(self.canvas.place_mode)
        self.canvas.set_place_mode(False)
        self.assertFalse(self.canvas.place_mode)
        self.canvas.set_edit_mode(False)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
