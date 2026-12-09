"""执行前自检结果：逐项清单 + 明确选择「仍然开始」或「返回修改」。"""

from __future__ import annotations

from PyQt5.QtWidgets import QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout, QWidget

from gui.widgets import make_button
from services.preflight_service import PreflightReport


class PreflightDialog(QDialog):
    """只在实际点击开始测试时出现，不会在后台反复打断操作。"""

    def __init__(self, report: PreflightReport, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.report = report
        self.start_requested = False
        self.setWindowTitle("执行前自检")
        self.setMinimumWidth(620)
        self.setMinimumHeight(420)
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(12)

        status = "自检通过" if self.report.ok else "自检发现问题"
        title = QLabel(status)
        title.setStyleSheet(
            "font-size:20px; font-weight:700; "
            + ("color:#15803d;" if self.report.ok else "color:#b91c1c;")
        )
        root.addWidget(title)
        hint = QLabel("自检只读取设备状态，不会写入测试数据。阻塞项建议处理后再开始。")
        hint.setObjectName("cardHint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(self.report.as_text())
        text.setStyleSheet("font-family: 'Microsoft YaHei UI'; font-size: 13px;")
        root.addWidget(text, 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        buttons.addStretch(1)
        back = make_button("返回修改")
        back.clicked.connect(self.reject)
        buttons.addWidget(back)
        start = make_button("仍然开始测试" if not self.report.ok else "开始测试", primary=True)
        start.setEnabled(bool(self.report.items))
        start.clicked.connect(self._start)
        buttons.addWidget(start)
        root.addLayout(buttons)

    def _start(self) -> None:
        self.start_requested = True
        self.accept()

    def exec_and_check(self) -> bool:
        self.exec_()
        return self.start_requested and self.result() == QDialog.Accepted
