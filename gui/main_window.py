"""主窗口：顶部常驻设备状态栏 + 左侧一级导航 + 模块内页签。

Parallel-development boundary:
    * Pages never navigate by stack index; they emit page keys such as
      ``"execution"`` and this window resolves the module/tab.
    * ``PAGE_ORDER`` is kept only for old ``gui.ini`` files and legacy callers.
    * Project selection is fanned out through ``_sync_project()`` exactly once,
      so adding a page only requires registering it in ``MODULE_PAGES`` and
      ``self._pages``.
"""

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
    QScrollArea,
    QShortcut,
    QStackedWidget,
    QStatusBar,
    QStyle,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from gui.context import AppContext
from gui.device_page import DevicePage
from gui.execution_page import ExecutionPage
from gui.geo_map_page import GeoMapPage
from gui.indoor_map_page import IndoorMapPage
from gui.map_scan_page import MapScanPage
from gui.monitor_page import MonitorPage
from gui.point_page import PointPage
from gui.project_page import ProjectPage
from gui.results_page import ResultsPage
from gui.site_cell_page import SiteCellPage
from gui.trace_page import TracePage
from gui.widgets import DeviceStatusBar, make_button

logger = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    """五个一级模块（页内 Tab） + 常驻设备状态栏 + 提示 / 托盘 / 快捷键。"""

    # 1360x880 是开发机上的舒适尺寸；14 寸 1080P 在 150% 缩放下只有
    # 约 1280x672 的可用逻辑区域，因此启动尺寸必须按屏幕收敛。
    DEFAULT_WINDOW_SIZE = (1360, 880)
    MIN_WINDOW_SIZE = (1100, 640)
    SCREEN_MARGIN = 32

    # Navigation contract: the tuple order is the sidebar order and must match
    # MODULE_PAGES. Never insert a page by shifting hard-coded indices; add a
    # new key to MODULE_PAGES/PAGE_TITLES/self._pages instead.
    NAV_ITEMS = (
        ("工程与点位", "工程生命周期 / 采样点与地图布点（Ctrl+1）"),
        ("设备与采集", "ADB 设备 / 测试执行 / 实时分析（Ctrl+2）"),
        ("轨迹与地图", "测试轨迹 / 离线地理图 / 室内热力图（Ctrl+3）"),
        ("结果与导出", "工程汇总 / 明细 / 导出中心（Ctrl+4）"),
        ("工参与资料", "基站工参 / 邻区关系（Ctrl+5）"),
    )
    MODULE_PAGES = (
        (("project", "工程管理"), ("points", "采样点配置")),
        (("device", "设备连接"), ("execution", "测试执行"), ("monitor", "实时分析")),
        (
            ("trace", "测试轨迹"),
            ("geo", "离线地理图"),
            ("scan", "扫图采样"),
            ("indoor", "室内热力图"),
        ),
        (("results", "结果与导出"),),
        (("site", "基站工参"),),
    )
    PAGE_TITLES = {
        "project": "工程管理",
        "points": "采样点配置",
        "device": "设备连接",
        "execution": "测试执行",
        "monitor": "实时分析",
        "results": "结果与导出",
        "trace": "测试轨迹",
        "site": "基站工参",
        "geo": "离线地理图",
        "scan": "扫图采样",
        "indoor": "室内热力图",
    }
    # 兼容旧版 gui.ini 的 last_page 与外部调用；新逻辑优先使用 last_page_key。
    PAGE_ORDER = (
        "project",
        "points",
        "device",
        "execution",
        "monitor",
        "results",
        "trace",
        "site",
        "geo",
        "indoor",
        "scan",
    )

    def __init__(self, context: AppContext) -> None:
        super().__init__()
        self.context = context
        self._syncing_project = False
        self._alert_timer = QTimer(self)
        self._alert_timer.setSingleShot(True)
        self._alert_timer.timeout.connect(self._hide_alert)
        self.setWindowTitle("4G 射频信号全量采集工具")
        self._apply_initial_geometry()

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
        self.trace_page = TracePage(context)
        self.site_cell_page = SiteCellPage(context)
        self.geo_map_page = GeoMapPage(context)
        self.scan_page = MapScanPage(context)
        self.indoor_page = IndoorMapPage(context)
        self._pages = {
            "project": self.project_page,
            "points": self.point_page,
            "device": self.device_page,
            "execution": self.execution_page,
            "monitor": self.monitor_page,
            "results": self.results_page,
            "trace": self.trace_page,
            "site": self.site_cell_page,
            "geo": self.geo_map_page,
            "scan": self.scan_page,
            "indoor": self.indoor_page,
        }
        self.stack = QStackedWidget()
        self._module_tabs: list[QTabWidget] = []
        self._page_tabs: dict[str, QTabWidget] = {}
        self._page_scrolls: dict[str, QScrollArea] = {}
        self._page_tab_index: dict[str, int] = {}
        self._page_module: dict[str, int] = {}
        self._module_last_page: dict[int, str] = {}
        self._switching_nav = False
        self._current_page_key = "project"
        for module_index, pages in enumerate(self.MODULE_PAGES):
            tabs = QTabWidget()
            tabs.setObjectName("moduleTabs")
            tabs.setDocumentMode(True)
            tabs.tabBar().setObjectName("moduleTabBar")
            if len(pages) == 1:
                # 单页模块不需要再显示一条只有 1 个 Tab 的页签栏
                tabs.tabBar().setVisible(False)
            for page_key, title in pages:
                page = self._pages[page_key]
                scroll = self._wrap_page(page)
                tab_index = tabs.addTab(scroll, title)
                self._page_scrolls[page_key] = scroll
                self._page_tabs[page_key] = tabs
                self._page_tab_index[page_key] = tab_index
                self._page_module[page_key] = module_index
            tabs.currentChanged.connect(
                lambda tab_index, module=module_index: self._on_tab_changed(module, tab_index)
            )
            self.stack.addWidget(tabs)
            self._module_tabs.append(tabs)
            self._module_last_page[module_index] = pages[0][0]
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
    # 窗口尺寸 / 高 DPI 适配
    # ------------------------------------------------------------------
    @staticmethod
    def _wrap_page(page: QWidget) -> QScrollArea:
        """页面内容超过可用高度时滚动，而不是把底部按钮挤出屏幕。

        14 寸 1080P 在 150% 缩放下，Windows 可用逻辑区域通常只有
        1280x672 左右；各业务页本身仍保留舒适的最小尺寸，外层由
        QScrollArea 兜底。
        """
        scroll = QScrollArea()
        scroll.setObjectName("pageScroll")
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setWidget(page)
        return scroll

    @staticmethod
    def _available_screen_geometry():
        screen = QApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else None

    def _apply_initial_geometry(self) -> None:
        """按当前屏幕可用区域确定启动尺寸，避免高缩放笔记本上越界。"""
        available = self._available_screen_geometry()
        if available is None:
            self.setMinimumSize(*self.MIN_WINDOW_SIZE)
            self.resize(*self.DEFAULT_WINDOW_SIZE)
            return
        max_width = max(1, available.width() - self.SCREEN_MARGIN)
        max_height = max(1, available.height() - self.SCREEN_MARGIN)
        min_width = min(self.MIN_WINDOW_SIZE[0], max(800, max_width))
        min_height = min(self.MIN_WINDOW_SIZE[1], max(480, max_height))
        self.setMinimumSize(min_width, min_height)
        width = min(self.DEFAULT_WINDOW_SIZE[0], max(min_width, max_width))
        height = min(self.DEFAULT_WINDOW_SIZE[1], max(min_height, max_height))
        self.resize(width, height)
        self.move(
            available.x() + max(0, (available.width() - width) // 2),
            available.y() + max(0, (available.height() - height) // 2),
        )

    def _fit_window_to_screen(self) -> None:
        """把旧 gui.ini 里过大的窗口/越界位置收敛回当前屏幕。"""
        if self.isMaximized() or self.isFullScreen():
            return
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        max_width = max(1, available.width() - self.SCREEN_MARGIN)
        max_height = max(1, available.height() - self.SCREEN_MARGIN)
        min_width = min(self.MIN_WINDOW_SIZE[0], max(800, max_width))
        min_height = min(self.MIN_WINDOW_SIZE[1], max(480, max_height))
        self.setMinimumSize(min_width, min_height)
        width = max(min_width, min(self.width(), max_width))
        height = max(min_height, min(self.height(), max_height))
        if (width, height) != (self.width(), self.height()):
            self.resize(width, height)
        frame = self.frameGeometry()
        x = min(max(frame.x(), available.x()), available.x() + available.width() - width)
        y = min(max(frame.y(), available.y()), available.y() + available.height() - height)
        if (x, y) != (frame.x(), frame.y()):
            self.move(x, y)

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
            button.clicked.connect(lambda _checked, i=index: self._switch_module(i))
            layout.addWidget(button)
            self.nav_buttons.append(button)
        layout.addStretch(1)

        self.sidebar_hint = QLabel("Ctrl+1~5 切换模块 · 页内 Tab 切换功能\n数据库为唯一数据源\n界面只通过服务层读写")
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
            self.trace_page,
            self.site_cell_page,
            self.geo_map_page,
            self.scan_page,
            self.indoor_page,
        ):
            page.notify.connect(self._show_status)
        for page in (
            self.point_page,
            self.execution_page,
            self.monitor_page,
            self.results_page,
            self.trace_page,
            self.site_cell_page,
            self.geo_map_page,
            self.scan_page,
            self.indoor_page,
        ):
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
        self.execution_page.context_changed.connect(self._update_context)
        self.monitor_page.alert.connect(self._on_monitor_alert)
        self.monitor_page.snapshot_ready.connect(self._on_monitor_snapshot)
        self.scan_page.scan_state_changed.connect(self._on_scan_state)
        self.scan_page.navigate_requested.connect(self._switch_page)
        self.indoor_page.navigate_requested.connect(self._switch_page)
        self.project_page.set_device_hint_provider(self.device_page.current_device_text)

    # ------------------------------------------------------------------
    # 导航与状态栏
    # ------------------------------------------------------------------
    def _switch_module(self, index: int) -> None:
        """切换一级模块；模块内保留上次使用的 Tab。

        English: this is intentionally index-based because it is the only entry
        point bound to the sidebar buttons. All other callers should use page
        keys through ``_select_page``.
        """
        if not 0 <= index < len(self.NAV_ITEMS):
            return
        pages = self.MODULE_PAGES[index]
        page_key = self._module_last_page.get(index, pages[0][0])
        if page_key not in {key for key, _title in pages}:
            page_key = pages[0][0]
        self._select_page(page_key)

    def _on_tab_changed(self, module_index: int, tab_index: int) -> None:
        if self._switching_nav:
            return
        pages = self.MODULE_PAGES[module_index]
        if not 0 <= tab_index < len(pages):
            return
        page_key = pages[tab_index][0]
        self._module_last_page[module_index] = page_key
        self._current_page_key = page_key
        if 0 <= module_index < len(self.nav_buttons):
            self.nav_buttons[module_index].setChecked(True)
        self.stack.setCurrentIndex(module_index)
        self._refresh_page(page_key)
        self._remember_page(module_index, page_key)
        self._refresh_page_hint(module_index, page_key)

    def _select_page(self, page_key: str, *, refresh: bool = True) -> None:
        """按页面 key 切换（自动定位到所属模块与 Tab）。

        English: ``_switching_nav`` suppresses the ``currentChanged`` cascade
        while both the module stack and the inner tab are moved.
        """
        if page_key not in self._pages:
            return
        module_index = self._page_module[page_key]
        tabs = self._page_tabs[page_key]
        tab_index = self._page_tab_index[page_key]
        self._switching_nav = True
        try:
            self.stack.setCurrentIndex(module_index)
            tabs.setCurrentIndex(tab_index)
        finally:
            self._switching_nav = False
        self.nav_buttons[module_index].setChecked(True)
        self._module_last_page[module_index] = page_key
        self._current_page_key = page_key
        if refresh:
            self._refresh_page(page_key)
        self._remember_page(module_index, page_key)
        self._refresh_page_hint(module_index, page_key)

    def _switch_page(self, page: int | str) -> None:
        """兼容入口：支持页面 key，也支持旧版 0~9 页面序号。"""
        if isinstance(page, str):
            self._select_page(page)
            return
        if 0 <= int(page) < len(self.PAGE_ORDER):
            self._select_page(self.PAGE_ORDER[int(page)])

    def _remember_page(self, module_index: int, page_key: str) -> None:
        settings = self.context.settings
        if settings is None:
            return
        settings.set_last_page(module_index)
        settings.set_last_page_key(page_key)

    def _refresh_page(self, page_key: str) -> None:
        """只刷新目标页面；切页刷新不能反向触发全页工程同步。"""
        page = self._pages.get(page_key)
        if page is None:
            return
        self._syncing_project = True
        try:
            if page_key == "project":
                page.refresh()
            elif page_key == "device":
                # 设备页有自己的 3 秒扫描定时器；切页不额外打断 adb
                pass
            else:
                page.reload_projects()
        finally:
            self._syncing_project = False
        self._update_context()

    def current_page_key(self) -> str:
        return self._current_page_key

    def _refresh_page_hint(self, module_index: int, page_key: str) -> None:
        module_hints = {
            0: "Ctrl+1~5 切换模块 · 页内 Tab 切换功能",
            1: "设备会自动扫描；测试执行支持单点/批量/断点续测；实时分析随执行自动暂停/恢复",
            2: "轨迹、地理图与室内热力图共用工程；室外地图保持原样",
            3: "结果只读；点「导出中心」可批量导出 CSV / PDF",
            4: "工参库与人工邻区维护；PCI + CI 唯一标识小区",
        }
        page_hints = {
            "project": "工程生命周期 / 数据库维护 · F5 刷新",
            "points": "打开工程后可在此初始化点位；地图布点页可勾选 GPS 基点",
            "device": "断连只提示横幅，不打断测试",
            "execution": "Ctrl+Enter 测当前点 · Ctrl+Shift+Enter 批量 · F9 暂停/继续",
            "monitor": "实时信号 / 邻区 / 趋势 / 卫星定位；执行期间自动暂停",
            "results": "汇总 / 明细 / 导出中心（CSV / PDF）",
            "trace": "会话管理 · 逐样本采集 · 轨迹回放",
            "site": "工参库与人工邻区维护",
            "geo": "离线地理源登记；轨迹叠加到底图（室外模式保持原样）",
            "scan": "GPS 扫图采样：只写热力图样本，不生成测试点位 / 轨迹 / 事件",
            "indoor": "室内热力图：可融合扫图样本，按总体 / 频段 / 小区 / 基站批量导出",
        }
        self.sidebar_hint.setText(
            f"{module_hints.get(module_index, '')}\n"
            f"{page_hints.get(page_key, '')}\n"
            "数据库为唯一数据源\n界面只通过服务层读写"
        )

    # ------------------------------------------------------------------
    # 工程联动
    # ------------------------------------------------------------------
    def _on_page_project_changed(self, project_id: int, _source: QWidget) -> None:
        if self._syncing_project:
            return
        self._sync_project(int(project_id))

    def _sync_project(
        self, project_id: int, *, switch_to: int | str | None = None
    ) -> None:
        # English: re-entrancy guard. Page.set_project() emits project_changed
        # again; swallowing that echo prevents an infinite project-sync loop.
        self._syncing_project = True
        try:
            for page in (
                self.point_page,
                self.execution_page,
                self.monitor_page,
                self.results_page,
                self.trace_page,
                self.site_cell_page,
                self.geo_map_page,
                self.scan_page,
                self.indoor_page,
            ):
                page.set_project(project_id)
        finally:
            self._syncing_project = False
        settings = self.context.settings
        if settings is not None:
            settings.set_last_project_id(project_id)
        self._update_context()
        if switch_to is not None:
            self._switch_page(switch_to)

    def _open_project(self, project_id: int) -> None:
        self._sync_project(project_id, switch_to="points")

    def _resume_project(self, project_id: int) -> None:
        self._sync_project(project_id, switch_to="execution")

    def _update_context(self) -> None:
        """顶部第二行：工程编号 · 站点 · 楼层 · 当前点位。"""
        project_id = self.execution_page._project_id or self.point_page._project_id
        parts: list[str] = []
        if project_id is not None:
            try:
                project = self.context.project_service.get_project(int(project_id))
            except Exception:  # noqa: BLE001 - 顶部提示不能影响主流程
                project = None
            if project is not None:
                project_no = str(project["project_no"] or "").strip()
                site_name = str(project["site_name"] or "").strip()
                if project_no:
                    parts.append(project_no)
                if site_name:
                    parts.append(site_name)
            else:
                parts.append(f"工程 #{project_id}")
        floor = self.execution_page.floor_combo.currentData()
        if floor:
            parts.append(str(floor))
        point_id = self.execution_page._current_point_id()
        located = False
        if point_id is not None:
            row = self.execution_page._rows.get(int(point_id))
            if row is not None:
                point_name = str(row["point_name"] or "").strip()
                if point_name:
                    parts.append(point_name)
                keys = row.keys()
                latitude = row["gnss_latitude"] if "gnss_latitude" in keys else None
                longitude = row["gnss_longitude"] if "gnss_longitude" in keys else None
                if latitude is not None and longitude is not None:
                    note = " · ".join(
                        part
                        for part in (
                            str(row["point_floor"] or "").strip()
                            if "point_floor" in keys
                            else "",
                            point_name,
                            "最近一次入库定位",
                        )
                        if part
                    )
                    self.device_status.set_coordinate(latitude, longitude, note=note)
                    located = True
        if not located:
            self.device_status.clear_point_location()
        self.device_status.set_context(" · ".join(parts))

    def _on_monitor_snapshot(self, snapshot: object) -> None:
        """实时页每次采样把最新 GNSS 推到顶部位置块。"""
        self.device_status.set_gnss(getattr(snapshot, "gnss", None))

    def _on_database_changed(self) -> None:
        self._syncing_project = True
        try:
            self.project_page.refresh()
            self.point_page.reload_projects()
            self.execution_page.reload_projects()
            self.monitor_page.reload_projects()
            self.results_page.reload_projects()
            self.trace_page.reload_projects()
            self.site_cell_page.reload_projects()
            self.geo_map_page.reload_projects()
            self.scan_page.reload_projects()
            self.indoor_page.reload_projects()
        finally:
            self._syncing_project = False
        self._update_context()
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
        # 执行期间暂停实时轮询，避免和采集争抢 adb；用户若手动停止则不再恢复。
        if running:
            self.monitor_page.pause_for_execution()
            self.scan_page.set_execution_running(True)
        else:
            self.scan_page.set_execution_running(False)
            self.monitor_page.resume_after_execution()
        if hasattr(self, "tray_stop_action"):
            self.tray_stop_action.setEnabled(bool(running))
        if self.tray is not None:
            self.tray.setToolTip(f"4G 勘测助手\n{message}")
        if running:
            self._show_alert(message, level="info", timeout_ms=8000)
        self._show_status(message)

    def _on_scan_state(self, running: bool) -> None:
        """扫图采样与实时分析互斥：扫图期间暂停实时轮询，结束后恢复。"""
        if running:
            self.monitor_page.pause_for_scan()
            self._show_status("扫图采样已开始：实时分析已暂停")
        else:
            self.monitor_page.resume_after_scan()
            self._show_status("扫图采样已停止")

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
        for index in range(len(self.NAV_ITEMS)):
            shortcut = QShortcut(QKeySequence(f"Ctrl+{index + 1}"), self)
            shortcut.activated.connect(lambda i=index: self._switch_module(i))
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
        if self._current_page_key == "device":
            self.device_page.refresh()
        else:
            self._refresh_page(self._current_page_key)
        self._show_status("当前页面已刷新")

    def _restore_window(self) -> None:
        settings = self.context.settings
        if settings is not None:
            geometry = settings.window_geometry()
            if geometry is not None:
                self.restoreGeometry(geometry)
            state = settings.window_state()
            if state is not None:
                self.restoreState(state)
        self._fit_window_to_screen()

    def _restore_session(self) -> None:
        settings = self.context.settings
        if settings is None:
            self._select_page("project")
            return
        project_id = settings.last_project_id()
        if project_id is not None and self.context.project_service.get_project(project_id) is not None:
            self._sync_project(project_id)
        page_key = settings.last_page_key()
        if page_key not in self._pages:
            index = settings.last_page()
            page_key = (
                self.PAGE_ORDER[index] if 0 <= index < len(self.PAGE_ORDER) else "project"
            )
        self._select_page(page_key)

    def _save_session(self) -> None:
        settings = self.context.settings
        if settings is None:
            return
        project_id = self.execution_page._project_id
        if project_id is not None:
            settings.set_last_project_id(project_id)
        settings.set_last_page(self.stack.currentIndex())
        settings.set_last_page_key(self._current_page_key)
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
        self.trace_page.stop()
        self.scan_page.stop()
        self.indoor_page.stop()
        if self.tray is not None:
            self.tray.hide()
        try:
            self.context.db.close_all()
        except Exception as exc:  # pragma: no cover - 关闭阶段仅记录
            logger.warning("关闭数据库连接失败：%s", exc)
        super().closeEvent(event)


