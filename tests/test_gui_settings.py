"""GUI 本地设置单测：JSON 参数、上次工程、splitter、导出目录。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

try:  # pragma: no cover - 环境相关
    from PyQt5.QtCore import QByteArray
except ImportError:  # pragma: no cover
    QByteArray = None  # type: ignore[assignment]

from gui.settings import GuiSettings


@unittest.skipUnless(QByteArray is not None, "PyQt5 未安装，跳过 GUI 设置测试")
class GuiSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self.path = Path(self._tmp_dir.name) / "gui.ini"
        self.settings = GuiSettings(self.path)

    def test_execution_round_trip(self) -> None:
        values = {
            "samples": 30,
            "ping_host": "223.5.5.5",
            "call_number": "10086",
            "hold_s": 45.5,
            "resume": True,
            "batch_range": "unfinished",
        }
        self.settings.save_execution(values)
        self.settings.sync()
        loaded = GuiSettings(self.path).execution()
        self.assertEqual(loaded, values)

    def test_session_and_export_dir(self) -> None:
        self.settings.set_last_project_id(42)
        self.settings.set_last_page(5)
        self.settings.set_last_page_key("execution")
        self.settings.set_export_dir(self.path.parent / "exports")
        self.settings.sync()

        reloaded = GuiSettings(self.path)
        self.assertEqual(reloaded.last_project_id(), 42)
        self.assertEqual(reloaded.last_page(), 5)
        self.assertEqual(reloaded.last_page_key(), "execution")
        self.assertEqual(reloaded.export_dir(), str(self.path.parent / "exports"))

    def test_splitter_and_window_geometry(self) -> None:
        self.settings.save_splitter("execution", [700, 400])
        geometry = QByteArray(b"geometry")
        self.settings.save_window(geometry)
        self.settings.sync()

        reloaded = GuiSettings(self.path)
        self.assertEqual(reloaded.splitter_sizes("execution"), [700, 400])
        self.assertEqual(bytes(reloaded.window_geometry() or b""), b"geometry")
        self.assertEqual(reloaded.splitter_sizes("missing"), [])

    def test_invalid_json_falls_back_to_empty_dict(self) -> None:
        self.settings.set_value("execution/params", "{not-json")
        self.settings.sync()
        self.assertEqual(self.settings.execution(), {})


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
