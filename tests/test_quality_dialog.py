"""语音质量弹窗单测：数字键、建议值兜底与取消标记。"""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:  # pragma: no cover - 环境相关
    from PyQt5.QtCore import QEvent, Qt
    from PyQt5.QtGui import QKeyEvent
    from PyQt5.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    QApplication = None  # type: ignore[assignment]

from gui.execution_page import QualityRequest
from gui.quality_dialog import QualityDialog


@unittest.skipUnless(QApplication is not None, "PyQt5 未安装，跳过质量弹窗测试")
class QualityDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])  # type: ignore[misc]

    def _dialog(self, result: str = "connected", connected: bool = True) -> QualityDialog:
        call = SimpleNamespace(result=result, connected=connected, duration_s=30.0, error="")
        request = QualityRequest(1, call)
        dialog = QualityDialog(request)
        self.addCleanup(dialog.close)
        self.addCleanup(dialog._timer.stop)
        return dialog

    def test_number_key_selects_quality(self) -> None:
        dialog = self._dialog()
        event = QKeyEvent(QEvent.KeyPress, Qt.Key_2, Qt.NoModifier)
        dialog.keyPressEvent(event)
        self.assertEqual(dialog.selected_code, "intermittent")
        self.assertFalse(dialog.auto_selected)

    def test_escape_uses_suggested_and_marks_cancelled(self) -> None:
        dialog = self._dialog()
        event = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        dialog.keyPressEvent(event)
        self.assertEqual(dialog.selected_code, "clear")
        self.assertTrue(dialog.auto_selected)
        self.assertTrue(dialog.cancelled)

    def test_no_answer_suggests_no_answer(self) -> None:
        dialog = self._dialog(result="no_answer", connected=False)
        dialog.use_suggested()
        self.assertEqual(dialog.selected_code, "no_answer")
        self.assertTrue(dialog.auto_selected)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
