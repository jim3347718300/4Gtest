"""主窗口：顶部常驻设备状态栏 + 左侧导航 + 三个功能页。"""

from __future__ import annotations

import logging
from datetime import datetime

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QShortcut,
    QStackedWidget,
    QStatusBar,
    QStyle,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from gui.context import AppContext
from gui.device_page import DevicePage
from gui.execution_page import ExecutionPage
from gui.monitor_page import MonitorPage
from gui.point_page import PointPage
from gui.project_page import ProjectPage
from gui.results_page import ResultsPage
from gui.widgets import DeviceStatusBar, make_button

logger = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    """六个功能页 + 常驻设备状态栏 + 非模态提示 / 托盘 / 快捷键。"""

    NAV_ITEMS = (
        ("工程管理", "工程生命周期 / 数据库维护（Ctrl+1）"),
        ("采样点配置", "楼层 / 点位模板 / 地图布点（Ctrl+2）"),
        ("设备连接", "ADB 设备 / 实时信号 / USB-WiFi（Ctrl+3）"),
        ("测试执行", "单点/批量/断点续测/语音拨测（Ctrl+4）"),
        ("实时分析", "实时信号/邻区/趋势/问题点位（Ctrl+5）"),
        ("结果与报告", "汇总/明细/CSV/PDF（Ctrl+6）"),
    )

    def __init__(self, context: AppContext) -> None:
        super().__init__()
        self.context = context
        self._syncing_project = False
        self._alert_timer = QTimer(self)
        self._alert_timer.setSingleShot(True)
        self._alert_timer.timeout.connect(self._hide_alert)
        self.setWindowTitle("4G 射频信号全量采集工具")
        self.resize(1360, 880)
        self.setMinimumSize(1180, 760)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.device_status = DeviceStatusBar()
        root.addWidget(self.device_status)
        root.addWidget(self._build_alert_banner())

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._build_sidebar())

        self.project_page = ProjectPage(context)
        self.point_page = PointPage(context)
        self.device_page = DevicePage(context)
        self.execution_page = ExecutionPage(context)
        self.monitor_page = MonitorPage(context)
        self.results_page = ResultsPage(context)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.project_page)
        self.stack.addWidget(self.point_page)
        self.stack.addWidget(self.device_page)
        self.stack.addWidget(self.execution_page)
        self.stack.addWidget(self.monitor_page)
        self.stack.addWidget(self.results_page)
        body.addWidget(self.stack, 1)
        root.addLayout(body, 1)
        self.setCentralWidget(central)

        self._build_status_bar()
        self._connect_signals()
        self._restore_window()
        self._setup_shortcuts()
        self._setup_tray()
        if context.device_service is None:
            self.device_status.set_error(context.device_error or "adb 不可用")
        self._restore_session()

    # ------------------------------------------------------------------
    # 布局
    # ------------------------------------------------------------------
    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(200)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(14, 18, 14, 14)
        layout.setSpacing(8)

        brand = QLabel("4G 勘测助手")
        brand.setObjectName("brand")
        brand_sub = QLabel("室内分布工程采集 / 配置")
        brand_sub.setObjectName("brandSub")
        layout.addWidget(brand)
        layout.addWidget(brand_sub)
        layout.addSpacing(14)

        self.nav_buttons: list[QPushButton] = []
        for index, (title, hint) in enumerate(self.NAV_ITEMS):
            button = QPushButton(title)
            button.setObjectName("navButton")
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.setToolTip(hint)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda _checked, i=index: self._switch_page(i))
            layout.addWidget(button)
            self.nav_buttons.append(button)
        layout.addStretch(1)

        self.sidebar_hint = QLabel("数据库为唯一数据源\n界面只通过服务层读写")
        self.sidebar_hint.setObjectName("sidebarHint")
        self.sidebar_hint.setWordWrap(True)
        layout.addWidget(self.sidebar_hint)
        return sidebar

    def _build_alert_banner(self) -> QFrame:
        """顶部非模态提示条：告警不再抢焦点，也不会阻塞执行。"""
        self.alert_frame = QFrame()
        self.alert_frame.setObjectName("alertBanner")
        self.alert_frame.setVisible(False)
        layout = QHBoxLayout(self.alert_frame)
        layout.setContentsMargins(18, 7, 12, 7)
        layout.setSpacing(10)
        self.alert_label = QLabel("")
        self.alert_label.setObjectName("alertText")
        self.alert_label.setWordWrap(True)
        self.alert_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.alert_label, 1)
        close_btn = make_button("关闭")
        close_btn.setFixedWidth(64)
        close_btn.clicked.connect(self._hide_alert)
        layout.addWidget(close_btn)
        return self.alert_frame

    def _show_alert(self, message: str, *, level: str = "warn", timeout_ms: int = 10000) -> None:
        colors = {
            "warn": ("#fffbeb", "#92400e", "#f59e0b"),
            "error": ("#fef2f2", "#b91c1c", "#dc2626"),
            "info": ("#eff6ff", "#1e3a8a", "#2563eb"),
        }
        background, foreground, border = colors.get(level, colors["warn"])
        self.alert_frame.setStyleSheet(
            f"QFrame#alertBanner {{ background:{background}; border-bottom:1px solid {border}; }}"
            f"QLabel#alertText {{ color:{foreground}; font-weight:600; }}"
        )
        self.alert_label.setText(str(message))
        self.alert_frame.setVisible(True)
        if timeout_ms > 0:
            self._alert_timer.start(int(timeout_ms))
        else:
            self._alert_timer.stop()
        if level in ("warn", "error"):
            QApplication.alert(self, 5000)

    def _hide_alert(self) -> None:
        self._alert_timer.stop()
        self.alert_frame.setVisible(False)

    def _build_status_bar(self) -> None:
        bar = QStatusBar()
        self.setStatusBar(bar)
        path = str(self.context.db_path) if self.context.db_path else ":memory:"
        self.db_label = QLabel(f"数据库：{path}")
        bar.addWidget(self.db_label)
        self.clock_label = QLabel("")
        bar.addPermanentWidget(self.clock_label)
        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(1000)
        self._clock_timer.timeout.connect(self._tick_clock)
        self._clock_timer.start()
        self._tick_clock()

    # ------------------------------------------------------------------
    # 信号联动
    # ------------------------------------------------------------------
    def _connect_signals(self) -> None:
        self.project_page.project_opened.connect(self._open_project)
        self.project_page.resume_requested.connect(self._resume_project)
        self.project_page.database_changed.connect(self._on_database_changed)
        for page in (
            self.project_page,
            self.point_page,
            self.device_page,
            self.execution_page,
            self.monitor_page,
            self.results_page,
        ):
            page.notify.connect(self._show_status)
        for page in (self.point_page, self.execution_page, self.monitor_page, self.results_page):
            page.project_changed.connect(
                lambda project_id, source=page: self._on_page_project_changed(project_id, source)
            )
        self.device_page.profiles_updated.connect(self._on_profiles)
        self.device_page.device_lost.connect(self._on_device_lost)
        self.device_page.scan_failed.connect(self._on_device_scan_failed)
        self.device_page.apk_failed.connect(self._on_device_apk_failed)
        self.execution_page.run_state_changed.connect(self._on_run_state)
        self.execution_page.progress_changed.connect(self._on_progress_update)
        self.execution_page.attention.connect(self._on_attention)
        self.monitor_page.alert.connect(self._on_monitor_alert)
        self.project_page.set_device_hint_provider(self.device_page.current_device_text)

    # ------------------------------------------------------------------
    # 导航与状态栏
    # ------------------------------------------------------------------
    def _switch_page(self, index: int) -> None:
        if not 0 <= index < len(self.nav_buttons):
            return
        # reload_projects 会触发 project_changed；切页只是刷新列表，不能反向触发全页同步。
        self._syncing_project = True
        try:
            if index == 1:
                self.point_page.reload_projects()
            elif index == 3:
                self.execution_page.reload_projects()
            elif index == 4:
                self.monitor_page.reload_projects()
            elif index == 5:
                self.results_page.reload_projects()
        finally:
            self._syncing_project = False
        self.stack.setCurrentIndex(index)
        for position, button in enumerate(self.nav_buttons):
            button.setChecked(position == index)
        settings = self.context.settings
        if settings is not None:
            settings.set_last_page(index)
        self._refresh_page_hint(index)

    def _refresh_page_hint(self, index: int) -> None:
        hints = {
            0: "Ctrl+1~6 切换页面 · F5 刷新当前页",
            1: "打开工程后可在此初始化点位；修改后按 F5 刷新",
            2: "设备会自动扫描；断连只提示横幅，不打断测试",
            3: "Ctrl+Enter 测当前点 · Ctrl+Shift+Enter 批量 · F9 暂停/继续",
            4: "异常事件通过顶部横幅提醒，可取消勾选静音",
            5: "结果只读；可导出点位/明细/拨测/性能 CSV 与 PDF 报告",
        }
        self.sidebar_hint.setText(f"{hints.get(index, '')}\n数据库为唯一数据源\n界面只通过服务层读写")

    # ------------------------------------------------------------------
    # 工程联动
    # ------------------------------------------------------------------
    def _on_page_project_changed(self, project_id: int, _source: QWidget) -> None:
        if self._syncing_project:
            return
        self._sync_project(int(project_id))

    def _sync_project(self, project_id: int, *, switch_to: int | None = None) -> None:
        self._syncing_project = True
        try:
            for page in (
                self.point_page,
                self.execution_page,
                self.monitor_page,
                self.results_page,
            ):
                page.set_project(project_id)
        finally:
            self._syncing_project = False
        settings = self.context.settings
        if settings is not None:
            settings.set_last_project_id(project_id)
        if switch_to is not None:
            self._switch_page(switch_to)

    def _open_project(self, project_id: int) -> None:
        self._sync_project(project_id, switch_to=1)

    def _resume_project(self, project_id: int) -> None:
        self._sync_project(project_id, switch_to=3)

    def _on_database_changed(self) -> None:
        self._syncing_project = True
        try:
            self.project_page.refresh()
            self.point_page.reload_projects()
            self.execution_page.reload_projects()
            self.monitor_page.reload_projects()
            self.results_page.reload_projects()
        finally:
            self._syncing_project = False
        self._show_status("数据库已更新，界面数据已重新加载")

    def _show_status(self, message: str) -> None:
        self.statusBar().showMessage(str(message), 8000)

    def _tick_clock(self) -> None:
        self.clock_label.setText(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    # ------------------------------------------------------------------
    # 设备状态联动
    # ------------------------------------------------------------------
    def _on_profiles(self, profiles: object) -> None:
        items = list(profiles)  # type: ignore[arg-type]
        serial = self.device_page.selected_serial
        profile = next((item for item in items if item.serial == serial), None)
        if profile is None:
            profile = next((item for item in items if item.online), None)
        if profile is None:
            if not items:
                self.device_status.set_idle("未检测到设备")
            return
        self.device_status.set_profile(profile)

    def _on_device_lost(self, serial: str) -> None:
        message = (
            f"设备已断开：{serial}。请检查数据线 / WiFi；长时间无人值守时测试会因采集中断而停止。"
        )
        self.device_status.set_error(message)
        self._show_status(message)
        self._show_alert(message, level="error", timeout_ms=0)
        self._tray_message("设备断连", message, warning=True)

    def _on_device_scan_failed(self, message: str) -> None:
        text = f"设备扫描失败：{message}"
        self.device_status.set_error(text)
        self._show_status(text)
        self._show_alert(text, level="warn", timeout_ms=12000)

    def _on_device_apk_failed(self, message: str) -> None:
        text = f"手机初始化失败：{message}"
        self._show_status(text)
        self._show_alert(text, level="warn", timeout_ms=12000)
        self._tray_message("手机初始化失败", text, warning=True)

    # ------------------------------------------------------------------
    # 执行状态 / 通知 / 托盘
    # ------------------------------------------------------------------
    def _on_run_state(self, running: bool, message: str) -> None:
        if hasattr(self, "tray_stop_action"):
            self.tray_stop_action.setEnabled(bool(running))
        if self.tray is not None:
            self.tray.setToolTip(f"4G 勘测助手\n{message}")
        if running:
            self._show_alert(message, level="info", timeout_ms=8000)
        self._show_status(message)

    def _on_progress_update(self, message: str) -> None:
        if self.tray is not None:
            self.tray.setToolTip(f"4G 勘测助手\n{message}")

    def _on_attention(self, message: str) -> None:
        self._show_alert(message, level="info", timeout_ms=9000)
        self._tray_message("4G 勘测助手", message)

    def _on_monitor_alert(self, message: str) -> None:
        self._show_alert(message, level="warn", timeout_ms=12000)
        self._tray_message("射频异常告警", message, warning=True)

    def _tray_message(self, title: str, message: str, *, warning: bool = False) -> None:
        if self.tray is None or not self.tray.isVisible():
            return
        icon = QSystemTrayIcon.Warning if warning else QSystemTrayIcon.Information
        self.tray.showMessage(title, str(message), icon, 6000)

    def _setup_tray(self) -> None:
        self.tray: QSystemTrayIcon | None = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = self.style().standardIcon(QStyle.SP_ComputerIcon)
        self.setWindowIcon(icon)
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip("4G 勘测助手")
        menu = QMenu(self)
        show_action = QAction("显示主窗口", self)
        show_action.triggered.connect(lambda _checked=False: self._restore_from_tray())
        menu.addAction(show_action)
        self.tray_start_action = QAction("测试当前点位", self)
        self.tray_start_action.triggered.connect(
            lambda _checked=False: self.execution_page.start_current()
        )
        menu.addAction(self.tray_start_action)
        self.tray_stop_action = QAction("停止当前测试", self)
        self.tray_stop_action.setEnabled(False)
        self.tray_stop_action.triggered.connect(
            lambda _checked=False: self.execution_page._stop_clicked()
        )
        menu.addAction(self.tray_stop_action)
        menu.addSeparator()
        quit_action = QAction("退出", self)
        quit_action.triggered.connect(lambda _checked=False: self.close())
        menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.DoubleClick, QSystemTrayIcon.Trigger):
            self._restore_from_tray()

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    # ------------------------------------------------------------------
    # 快捷键 / 会话
    # ------------------------------------------------------------------
    def _setup_shortcuts(self) -> None:
        self._shortcuts: list[QShortcut] = []
        for index in range(6):
            shortcut = QShortcut(QKeySequence(f"Ctrl+{index + 1}"), self)
            shortcut.activated.connect(lambda i=index: self._switch_page(i))
            self._shortcuts.append(shortcut)
        refresh = QShortcut(QKeySequence("F5"), self)
        refresh.activated.connect(self._refresh_current_page)
        self._shortcuts.append(refresh)
        start = QShortcut(QKeySequence("Ctrl+Return"), self)
        start.activated.connect(self.execution_page.start_current)
        self._shortcuts.append(start)
        start_enter = QShortcut(QKeySequence("Ctrl+Enter"), self)
        start_enter.activated.connect(self.execution_page.start_current)
        self._shortcuts.append(start_enter)
        batch = QShortcut(QKeySequence("Ctrl+Shift+Return"), self)
        batch.activated.connect(self.execution_page.start_batch)
        self._shortcuts.append(batch)
        pause = QShortcut(QKeySequence("F9"), self)
        pause.activated.connect(self.execution_page.toggle_pause)
        self._shortcuts.append(pause)

    def _refresh_current_page(self) -> None:
        index = self.stack.currentIndex()
        if index == 0:
            self.project_page.refresh()
        elif index == 1:
            self.point_page.reload_projects()
        elif index == 2:
            self.device_page.refresh()
        elif index == 3:
            self.execution_page.reload_projects()
        elif index == 4:
            self.monitor_page.reload_projects()
        elif index == 5:
            self.results_page.reload_projects()
        self._show_status("当前页面已刷新")

    def _restore_window(self) -> None:
        settings = self.context.settings
        if settings is None:
            return
        geometry = settings.window_geometry()
        if geometry is not None:
            self.restoreGeometry(geometry)
        state = settings.window_state()
        if state is not None:
            self.restoreState(state)

    def _restore_session(self) -> None:
        settings = self.context.settings
        if settings is None:
            self._switch_page(0)
            return
        project_id = settings.last_project_id()
        if project_id is not None and self.context.project_service.get_project(project_id) is not None:
            self._sync_project(project_id)
        index = settings.last_page()
        self._switch_page(index if 0 <= index < len(self.NAV_ITEMS) else 0)

    def _save_session(self) -> None:
        settings = self.context.settings
        if settings is None:
            return
        project_id = self.execution_page._project_id
        if project_id is not None:
            settings.set_last_project_id(project_id)
        settings.set_last_page(self.stack.currentIndex())
        settings.save_window(self.saveGeometry(), self.saveState())
        settings.sync()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._clock_timer.stop()
        self._save_session()
        self.device_page.stop()
        self.execution_page.stop()
        self.monitor_page.stop()
        self.point_page.stop()
        self.project_page.stop()
        if self.tray is not None:
            self.tray.hide()
        try:
            self.context.db.close_all()
        except Exception as exc:  # pragma: no cover - 关闭阶段仅记录
            logger.warning("关闭数据库连接失败：%s", exc)
        super().closeEvent(event)


