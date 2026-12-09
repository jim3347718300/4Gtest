"""语音拨测质量选择：大按钮 + 数字键 1~5 + 10 秒倒计时 + 任务栏提醒。

现场长时间值守时，弹窗必须一眼能看懂、单手能操作：
    * 1~5 直接选择，Esc 等同「使用建议值」并在执行日志中明确记录；
    * 倒计时结束不静默返回：界面会记录「超时按建议值」，方便事后追溯；
    * 弹出时闪烁任务栏，避免操作员切到别的窗口后错过。
"""

from __future__ import annotations

from typing import Any

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from db.models import VOICE_QUALITY, VOICE_QUALITY_PROFILE
from gui.widgets import make_button


class QualityDialog(QDialog):
    """一次人工听音选择；建议值只作为倒计时/取消的兜底，并会写进日志。"""

    COUNTDOWN_S = 10

    def __init__(self, request: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.request = request
        self.selected_code: str | None = None
        self.auto_selected = False
        self.cancelled = False
        self._remaining = self.COUNTDOWN_S
        self._suggested = str(getattr(request, "suggested", "clear"))

        self.setWindowTitle("语音拨测质量（请听音选择）")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setMinimumWidth(520)
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        QApplication.alert(self, 0)
        QApplication.beep()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 18)
        root.setSpacing(12)

        title = QLabel("请选择本次通话质量")
        title.setStyleSheet("font-size:20px; font-weight:700; color:#0f172a;")
        root.addWidget(title)

        describe = QLabel(str(getattr(self.request, "describe", lambda: "")()))
        describe.setWordWrap(True)
        describe.setStyleSheet(
            "color:#334155; font-size:14px; background:#f8fafc; "
            "border:1px solid #e5e7eb; border-radius:8px; padding:10px;"
        )
        root.addWidget(describe)

        tip = QLabel("数字键 1~5 直接选择；Esc = 使用建议值（会写入执行日志）")
        tip.setObjectName("cardHint")
        tip.setWordWrap(True)
        root.addWidget(tip)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        for index, (code, label) in enumerate(VOICE_QUALITY.items(), start=1):
            mos, _result = VOICE_QUALITY_PROFILE.get(code, (None, ""))
            text = f"{index}  {label}"
            if mos is not None:
                text += f"（MOS {mos:g}）"
            button = make_button(text, primary=code == self._suggested)
            button.setMinimumHeight(52)
            button.setStyleSheet("font-size:15px;")
            button.clicked.connect(lambda _checked=False, value=code: self.answer(value))
            row, column = divmod(index - 1, 3)
            grid.addWidget(button, row, column)
        root.addLayout(grid)

        countdown_row = QHBoxLayout()
        countdown_row.setSpacing(10)
        self.countdown_label = QLabel("")
        self.countdown_label.setStyleSheet("color:#b45309; font-weight:600;")
        countdown_row.addWidget(self.countdown_label, 1)
        fallback = make_button("使用建议值")
        fallback.clicked.connect(self.use_suggested)
        countdown_row.addWidget(fallback)
        root.addLayout(countdown_row)

        self.progress = QProgressBar()
        self.progress.setRange(0, self.COUNTDOWN_S)
        self.progress.setValue(self.COUNTDOWN_S)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        root.addWidget(self.progress)
        self._update_countdown()

    # ------------------------------------------------------------------
    # 选择
    # ------------------------------------------------------------------
    def answer(self, code: str) -> None:
        if code not in VOICE_QUALITY:
            return
        self._timer.stop()
        self.selected_code = code
        self.auto_selected = False
        self.cancelled = False
        self.accept()

    def use_suggested(self) -> None:
        self._timer.stop()
        self.selected_code = self._suggested
        self.auto_selected = True
        self.cancelled = False
        self.accept()

    def reject(self) -> None:  # noqa: D401 - Qt 语义
        """Esc / 关闭窗口：明确回退到建议值，并标记 cancelled 供页面记录。"""
        self._timer.stop()
        self.selected_code = self._suggested
        self.auto_selected = True
        self.cancelled = True
        super().reject()

    # ------------------------------------------------------------------
    # 倒计时 / 键盘
    # ------------------------------------------------------------------
    def _tick(self) -> None:
        self._remaining -= 1
        self._update_countdown()
        if self._remaining <= 0:
            self.use_suggested()

    def _update_countdown(self) -> None:
        label = VOICE_QUALITY.get(self._suggested, self._suggested)
        self.countdown_label.setText(
            f"{max(0, self._remaining)} 秒后按建议值「{label}」记录；请尽快选择"
        )
        self.progress.setValue(max(0, self._remaining))

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.key() in (Qt.Key_1, Qt.Key_2, Qt.Key_3, Qt.Key_4, Qt.Key_5):
            index = int(event.key()) - int(Qt.Key_1)
            codes = list(VOICE_QUALITY.keys())
            if 0 <= index < len(codes):
                self.answer(codes[index])
                return
        if event.key() == Qt.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(event)
