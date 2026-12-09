"""平面图位图化单测：图片缩放/编码、PDF 渲染、DXF 拒绝与依赖缺失降级。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gui.map_image import (
    CAD_HINT,
    MAX_MAP_EDGE,
    PDF_AVAILABLE,
    MapFormatError,
    MapImageError,
    pdf_page_count,
    qimage_from_bytes,
    rasterize,
)
from tests.map_fixtures import PNG_MAGIC, make_png

try:  # pragma: no cover - 环境相关
    from PyQt5.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    QApplication = None  # type: ignore[assignment]

try:  # pragma: no cover - 环境相关
    import pypdfium2
except ImportError:  # pragma: no cover
    pypdfium2 = None  # type: ignore[assignment]


@unittest.skipUnless(QApplication is not None, "PyQt5 未安装，跳过平面图渲染测试")
class MapImageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])  # type: ignore[misc]

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _write(self, name: str, data: bytes) -> Path:
        path = self.dir / name
        path.write_bytes(data)
        return path

    # ------------------------------------------------------------------
    def test_rasterize_png_returns_png_bytes(self) -> None:
        path = self._write("1f.png", make_png(40, 30))
        raster = rasterize(path)
        self.assertEqual(raster.source_format, "png")
        self.assertEqual((raster.width, raster.height), (40, 30))
        self.assertTrue(raster.data.startswith(PNG_MAGIC))
        self.assertEqual((raster.source_page, raster.page_count), (1, 1))
        self.assertEqual(raster.original_name, "1f.png")
        self.assertIn("40×30", raster.summary())
        image = qimage_from_bytes(raster.data)
        self.assertEqual((image.width(), image.height()), (40, 30))

    def test_rasterize_downscales_long_edge(self) -> None:
        path = self._write("big.png", make_png(6000, 40))
        raster = rasterize(path, max_edge=1000)
        self.assertEqual(raster.width, 1000)
        self.assertLessEqual(max(raster.width, raster.height), 1000)
        self.assertGreater(raster.height, 0)

    def test_rasterize_rejects_cad_and_unknown(self) -> None:
        dxf = self._write("plan.dxf", b"0\nSECTION\n")
        with self.assertRaises(MapFormatError) as ctx:
            rasterize(dxf)
        self.assertEqual(str(ctx.exception), CAD_HINT)
        with self.assertRaises(MapFormatError):
            rasterize(self._write("plan.txt", b"hello"))
        with self.assertRaises(MapImageError):
            rasterize(self.dir / "missing.png")

    @unittest.skipUnless(pypdfium2 is not None, "pypdfium2 未安装，跳过 PDF 渲染测试")
    def test_pdf_page_count_and_render(self) -> None:
        path = self.dir / "plan.pdf"
        document = pypdfium2.PdfDocument.new()
        document.new_page(200, 100)
        document.new_page(200, 100)
        document.save(str(path))
        document.close()

        self.assertEqual(pdf_page_count(path), 2)
        raster = rasterize(path, page=2)
        self.assertEqual(raster.source_format, "pdf")
        self.assertEqual((raster.source_page, raster.page_count), (2, 2))
        self.assertTrue(raster.data.startswith(PNG_MAGIC))
        self.assertGreater(raster.width, 0)
        self.assertGreater(raster.height, 0)
        self.assertIn("第 2/2 页", raster.summary())
        with self.assertRaises(MapFormatError):
            rasterize(path, page=3)

    def test_pdf_without_pypdfium2_degrades(self) -> None:
        path = self._write("plan.pdf", b"%PDF-1.4\n")
        with mock.patch("gui.map_image._pdfium", None):
            with self.assertRaises(MapImageError) as ctx:
                rasterize(path)
        self.assertIn("pypdfium2", str(ctx.exception))

    def test_qimage_from_bytes_rejects_garbage(self) -> None:
        with self.assertRaises(MapImageError):
            qimage_from_bytes(b"not an image")

    def test_constants(self) -> None:
        self.assertEqual(MAX_MAP_EDGE, 4096)
        self.assertIsInstance(PDF_AVAILABLE, bool)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
