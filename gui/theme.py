"""界面主题：统一的浅色工程风 QSS + 信号等级配色。

界面与数据分离，这里只负责"长什么样"，不含任何业务逻辑。

English: object names in this QSS (``navButton``, ``deviceStatusBar``,
``metricChip`` ...) are a cross-file styling contract. Rename them only
together with the widget that sets ``setObjectName``.
"""

from __future__ import annotations

from PyQt5.QtWidgets import QApplication

# 信号等级 0~4 的颜色（0 = 无信号），顶部状态栏与表格共用
SIGNAL_COLORS: dict[int, str] = {
    4: "#16a34a",
    3: "#65a30d",
    2: "#d97706",
    1: "#dc2626",
    0: "#9ca3af",
}


def signal_color(level: int) -> str:
    return SIGNAL_COLORS.get(int(level), SIGNAL_COLORS[0])


APP_QSS = """
* { font-family: "Microsoft YaHei UI", "Segoe UI", "PingFang SC"; }
QWidget { font-size: 13px; color: #1f2937; }
QMainWindow, QDialog, QWidget#page { background: #f3f5f9; }
QScrollArea#pageScroll { border: none; background: #f3f5f9; }
QScrollArea#pageScroll > QWidget > QWidget { background: #f3f5f9; }
QToolTip { background: #111827; color: #f9fafb; border: none; padding: 4px 8px; }

/* ---------------- 左侧导航 ---------------- */
QFrame#sidebar { background: #111827; }
QLabel#brand { color: #f9fafb; font-size: 17px; font-weight: 700; }
QLabel#brandSub { color: #6b7280; font-size: 11px; }
QPushButton#navButton {
    color: #cbd5e1; background: transparent; border: none; border-radius: 8px;
    text-align: left; padding: 10px 14px; font-size: 14px;
}
QPushButton#navButton:hover { background: #1f2937; color: #f9fafb; }
QPushButton#navButton:checked { background: #2563eb; color: #ffffff; font-weight: 600; }
QLabel#sidebarHint { color: #6b7280; font-size: 11px; }

/* ---------------- 顶部设备状态栏 ---------------- */
QFrame#deviceStatusBar {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0f172a, stop:1 #1e293b);
    border-bottom: 3px solid #2563eb;
}
QLabel#statusDevice { color: #f9fafb; font-size: 15px; font-weight: 700; }
QLabel#statusContext { color: #bfdbfe; font-size: 12px; font-weight: 600; }
QLabel#statusMeta { color: #94a3b8; font-size: 11px; }
QLabel#statusTime { color: #64748b; font-size: 11px; }
QLabel#statusLed { font-size: 18px; }
QFrame#metricChip { background: rgba(255, 255, 255, 0.08); border-radius: 6px; }
QLabel#chipCaption { color: #94a3b8; font-size: 10px; }
QLabel#chipValue { color: #f9fafb; font-size: 14px; font-weight: 600; }

/* ---------------- 模块页内 Tab ---------------- */
QTabWidget#moduleTabs::pane {
    border: none; background: #f3f5f9;
}
QTabBar#moduleTabBar::tab {
    background: #e8edf5; color: #475569; border: none;
    border-top-left-radius: 7px; border-top-right-radius: 7px;
    padding: 8px 20px; margin-right: 4px; font-size: 13px;
}
QTabBar#moduleTabBar::tab:selected {
    background: #ffffff; color: #1d4ed8; font-weight: 700;
}
QTabBar#moduleTabBar::tab:hover { background: #dbeafe; color: #1e3a8a; }

/* ---------------- 卡片 ---------------- */
QFrame#card { background: #ffffff; border: 1px solid #e5e7eb; border-radius: 10px; }
QLabel#cardTitle { font-size: 14px; font-weight: 700; color: #111827; }
QLabel#cardHint { color: #6b7280; font-size: 11px; }
QLabel#sectionTitle { font-size: 20px; font-weight: 700; color: #0f172a; }
QLabel#sectionSub { color: #6b7280; font-size: 12px; }
QLabel#metricValue { font-size: 20px; font-weight: 700; color: #1d4ed8; }
QLabel#resultLabel { color: #065f46; background: #ecfdf5; border-radius: 6px; padding: 6px 10px; }
QLabel#warnLabel { color: #92400e; background: #fffbeb; border-radius: 6px; padding: 6px 10px; }

/* ---------------- 按钮 ---------------- */
QPushButton {
    background: #ffffff; border: 1px solid #d1d5db; border-radius: 6px;
    padding: 6px 14px; color: #1f2937;
}
QPushButton:hover { border-color: #2563eb; color: #1d4ed8; }
QPushButton:disabled { color: #9ca3af; border-color: #e5e7eb; background: #f9fafb; }
QPushButton[primary="true"] { background: #2563eb; border-color: #2563eb; color: #ffffff; font-weight: 600; }
QPushButton[primary="true"]:hover { background: #1d4ed8; border-color: #1d4ed8; }
QPushButton[danger="true"] { background: #ffffff; border-color: #fca5a5; color: #b91c1c; }
QPushButton[danger="true"]:hover { background: #fef2f2; border-color: #dc2626; }
QPushButton:checked { background: #dbeafe; border-color: #2563eb; color: #1d4ed8; }

/* ---------------- 输入 ---------------- */
QLineEdit, QComboBox, QSpinBox, QDateTimeEdit {
    background: #ffffff; border: 1px solid #d1d5db; border-radius: 6px;
    padding: 5px 8px; min-height: 20px;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDateTimeEdit:focus { border-color: #2563eb; }
QComboBox::drop-down { border: none; width: 20px; }
QCheckBox { spacing: 6px; }

/* ---------------- 表格 ---------------- */
QTableWidget, QTableView {
    background: #ffffff; border: 1px solid #e5e7eb; border-radius: 8px;
    gridline-color: #f1f5f9; alternate-background-color: #f8fafc;
    selection-background-color: #dbeafe; selection-color: #1e3a8a;
}
QHeaderView::section {
    background: #f8fafc; color: #475569; font-weight: 600;
    border: none; border-bottom: 1px solid #e5e7eb; padding: 7px 8px;
}
QTableWidget::item { padding: 4px 6px; }

/* ---------------- 其他 ---------------- */
QGroupBox {
    border: 1px solid #e5e7eb; border-radius: 8px; margin-top: 10px;
    background: #ffffff; padding-top: 8px;
}
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 4px; color: #334155; }
QSplitter::handle { background: #e5e7eb; width: 2px; height: 2px; }
QStatusBar { background: #ffffff; border-top: 1px solid #e5e7eb; color: #6b7280; }
QScrollBar:vertical { width: 10px; background: transparent; }
QScrollBar::handle:vertical { background: #cbd5e1; border-radius: 5px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
"""


def apply_theme(app: QApplication) -> None:
    """应用全局样式（重复调用无副作用）。"""
    app.setStyle("Fusion")
    app.setStyleSheet(APP_QSS)
