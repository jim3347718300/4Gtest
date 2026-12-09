"""自动化测试执行页：单点 / 批量 / 暂停 / 继续 / 跳过 / 断点续测。

English threading contract: all adb/test work runs through ``TaskRunner``.
Worker-thread results are marshalled back with pyqtSignals; widgets must only
be touched on the GUI thread. ``QualityRequest`` blocks the worker until the
operator answers, which is why it carries an explicit ``threading.Event``.
"""

from __future__ import annotations

import sqlite3
import threading
from typing import Any

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QImage
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from collector.network_probe import DEFAULT_PING_HOST, PING_HOST_PRESETS
from db.models import (
    CALL_RESULT,
    PHOTO_DIRECTION,
    POINT_STATUS,
    PROJECT_STATUS,
    VOICE_QUALITY,
    label_of,
)
from gui.context import AppContext
from gui.export_center import ExportCenterDialog
from gui.export_paths import choose_export_path
from gui.map_canvas import MapCanvas, MarkerVisual
from gui.map_image import qimage_from_bytes
from gui.preflight_dialog import PreflightDialog
from gui.quality_dialog import QualityDialog
from gui.widgets import (
    Card,
    ResponsiveSplitter,
    confirm,
    format_coord,
    make_button,
    set_table_columns,
    show_error,
)
from gui.workers import TaskRunner
from services.preflight_service import PreflightReport, run_preflight
from services.test_execution_service import PointOutcome, RunControl, TestOptions, TestProgress

_STATUS_COLORS = {
    "done": "#15803d",
    "testing": "#1d4ed8",
    "failed": "#b91c1c",
    "skipped": "#6b7280",
    "pending": "#334155",
}


class QualityRequest:
    """工作线程 -> 主线程的人工质量选择请求（阻塞等待对话框）。

    English: the worker owns ``done``; the GUI thread must set ``choice`` and
    then call ``done.set()``. Never destroy the dialog without releasing it,
    otherwise the test thread hangs.
    """

    def __init__(self, index: int, call: Any) -> None:
        self.index = index
        self.call = call
        self.choice = self.suggested
        self.done = threading.Event()

    @property
    def suggested(self) -> str:
        result = str(getattr(self.call, "result", "no_answer"))
        if result == "dropped":
            return "dropped"
        if result == "no_answer" or not getattr(self.call, "connected", False):
            return "no_answer"
        return "clear"

    def describe(self) -> str:
        duration = float(getattr(self.call, "duration_s", 0.0) or 0.0)
        result = str(getattr(self.call, "result", "no_answer"))
        label = {"connected": "接通", "no_answer": "未接通", "dropped": "掉话"}.get(result, result)
        error = str(getattr(self.call, "error", "") or "")
        text = f"第 {self.index} 次拨测：{label}，通话 {duration:g}s"
        if error:
            text += f"（{error}）"
        return text


class ExecutionPage(QWidget):
    """自动化测试执行（所有写库经由 TestExecutionService / DAO）。"""

    notify = pyqtSignal(str)
    project_changed = pyqtSignal(int)
    context_changed = pyqtSignal()
    run_state_changed = pyqtSignal(bool, str)
    progress_changed = pyqtSignal(str)
    attention = pyqtSignal(str)
    progress_received = pyqtSignal(object)
    quality_requested = pyqtSignal(object)

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.runner = TaskRunner()
        self._project_id: int | None = None
        self._rows: dict[int, Any] = {}
        self._progress: dict[int, Any] = {}
        self._running = False
        self._preflight_busy = False
        self._preferred_project_id: int | None = None
        self._loading_settings = False
        self._quality_dialog: QualityDialog | None = None
        self.control: RunControl | None = None
        self._pending: list[QualityRequest] = []
        self._pending_lock = threading.Lock()
        self._syncing = False
        self._map_follow_header = True
        self._map_shown_id: int | None = None
        self._map_images: dict[int, QImage] = {}
        self._point_marker: dict[int, int] = {}
        self._marker_point: dict[int, int] = {}
        self._marker_rows: dict[int, Any] = {}
        self._settings_timer = QTimer(self)
        self._settings_timer.setSingleShot(True)
        self._settings_timer.setInterval(450)
        self._settings_timer.timeout.connect(self._save_settings)
        self._build_ui()
        self._connect_settings_signals()
        self._load_settings()
        self.progress_received.connect(self._on_progress)
        self.quality_requested.connect(self._ask_quality)
        self.reload_projects()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("自动化测试执行")
        title.setObjectName("sectionTitle")
        subtitle = QLabel("单点一键执行：全量射频 → Ping → 速率 → 5 次语音拨测；每步结果实时落库，可暂停/续测")
        subtitle.setObjectName("sectionSub")
        subtitle.setWordWrap(True)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_box.addWidget(title)
        title_box.addWidget(subtitle)

        header = QHBoxLayout()
        header.addLayout(title_box, 1)
        header.addWidget(QLabel("工程"))
        self.project_combo = QComboBox()
        self.project_combo.setMinimumWidth(320)
        self.project_combo.currentIndexChanged.connect(self._on_project_changed)
        header.addWidget(self.project_combo)
        header.addWidget(QLabel("楼层"))
        self.floor_combo = QComboBox()
        self.floor_combo.setMinimumWidth(110)
        self.floor_combo.currentIndexChanged.connect(self._on_floor_changed)
        header.addWidget(self.floor_combo)
        self.reload_btn = make_button("刷新")
        self.reload_btn.clicked.connect(self.reload_projects)
        header.addWidget(self.reload_btn)
        root.addLayout(header)

        root.addWidget(self._build_config_card())

        self.splitter = ResponsiveSplitter(Qt.Horizontal, narrow_below=1480)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_points_card())
        self.splitter.addWidget(self._build_map_card())
        self.splitter.addWidget(self._build_log_card())
        self.splitter.setSizes([680, 380, 310])  # 点位列表加「GPS坐标」列后留足宽度
        settings = self.context.settings
        sizes = settings.splitter_sizes("execution") if settings is not None else []
        if len(sizes) == 3:  # 旧版本的 2 列宽度直接丢弃，按新的三列默认值打开
            self.splitter.setSizes(sizes)
        self.splitter.splitterMoved.connect(self._save_splitter)
        root.addWidget(self.splitter, 1)

    def _build_config_card(self) -> Card:
        card = Card("执行参数", "语音拨测每次保持指定时长后自动挂断，质量由人工听音选择")
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        config = self.context.config
        self.samples_spin = QSpinBox()
        self.samples_spin.setRange(1, 100)
        self.samples_spin.setValue(int(config.sample_count))
        self.samples_spin.setSuffix(" 次")
        self.sample_interval_spin = QSpinBox()
        self.sample_interval_spin.setRange(100, 10000)
        self.sample_interval_spin.setSingleStep(100)
        self.sample_interval_spin.setValue(int(config.interval_ms))
        self.sample_interval_spin.setSuffix(" ms")
        self.ping_count_spin = QSpinBox()
        self.ping_count_spin.setRange(1, 20)
        self.ping_count_spin.setValue(int(config.ping_count))
        # Ping 目标：仍可手输任意 IP / 域名，下拉里预置国内常用目标；
        # 下拉项显示「IP（说明）」，选中后用 _on_ping_host_picked 只填回 IP。
        self.ping_host_combo = QComboBox()
        self.ping_host_combo.setEditable(True)
        self.ping_host_combo.setInsertPolicy(QComboBox.NoInsert)  # 手输内容不追加进下拉
        self.ping_host_combo.setMinimumWidth(200)
        for host, note in PING_HOST_PRESETS:
            self.ping_host_combo.addItem(f"{host}（{note}）", host)
        self.ping_host_combo.setCurrentIndex(-1)  # 默认不选中某项，只显示当前目标
        self.ping_host_combo.setEditText(str(config.ping_host or DEFAULT_PING_HOST))
        self.ping_host_combo.setToolTip(
            "可直接输入任意 IP / 域名；下拉里是常见的免费测速与公共 DNS 目标（可 Ping 通）"
        )
        self.ping_host_combo.activated[int].connect(self._on_ping_host_picked)
        self.call_number_edit = QLineEdit(config.voice_number)
        self.call_number_edit.setMinimumWidth(120)
        self.hold_spin = QDoubleSpinBox()
        self.hold_spin.setRange(5.0, 300.0)
        self.hold_spin.setDecimals(1)
        self.hold_spin.setValue(float(config.voice_hold_s))
        self.hold_spin.setSuffix(" 秒")
        self.loops_spin = QSpinBox()
        self.loops_spin.setRange(1, 20)
        self.loops_spin.setValue(int(config.voice_loops))
        self.loops_spin.setSuffix(" 次")
        self.connect_timeout_spin = QSpinBox()
        self.connect_timeout_spin.setRange(5, 180)
        self.connect_timeout_spin.setValue(int(config.voice_connect_timeout_s))
        self.connect_timeout_spin.setSuffix(" 秒")
        self.point_interval_spin = QDoubleSpinBox()
        self.point_interval_spin.setRange(0.0, 300.0)
        self.point_interval_spin.setDecimals(1)
        self.point_interval_spin.setValue(float(config.point_interval_s))
        self.point_interval_spin.setSuffix(" 秒")
        self.resume_check = QCheckBox("断点续测（跳过已完成步骤）")
        self.resume_check.setChecked(True)
        self.upload_check = QCheckBox("测试上传速率")
        self.upload_check.setChecked(True)
        # 可选步骤：每点开始前手机弹相机，按指南针朝向东/南/西/北各拍一张
        self.photos_check = QCheckBox("采集四周照片（东/南/西/北）")
        self.photos_check.setToolTip(
            "勾选后每个点位开始时会拉起手机相机：按提示转动手机，"
            "朝向进入目标象限并稳定后自动拍照，拍完 4 张自动回到电脑继续测试。\n"
            "需要 APK 1.4.0+、手机解锁且已授权相机权限；每点约多耗 30~60 秒。\n"
            "照片保存在软件目录 photos/ 下，并记录 SHA-256 校验值。"
        )

        fields = [
            ("采样次数", self.samples_spin),
            ("采样间隔", self.sample_interval_spin),
            ("Ping 次数", self.ping_count_spin),
            ("Ping 目标", self.ping_host_combo),
            ("拨测号码", self.call_number_edit),
            ("保持时长", self.hold_spin),
            ("拨测次数", self.loops_spin),
            ("接通超时", self.connect_timeout_spin),
            ("点位间隔", self.point_interval_spin),
        ]
        for index, (caption, widget) in enumerate(fields):
            row, column = divmod(index, 5)
            grid.addWidget(QLabel(caption), row * 2, column)
            grid.addWidget(widget, row * 2 + 1, column)
        grid.addWidget(self.resume_check, 4, 0, 1, 2)
        grid.addWidget(self.upload_check, 4, 2, 1, 2)
        grid.addWidget(self.photos_check, 5, 0, 1, 4)
        card.add_layout(grid)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.single_btn = make_button("测试当前点位", primary=True, tooltip="快捷键 Ctrl+Enter")
        self.single_btn.clicked.connect(self._start_single)
        self.batch_btn = make_button("开始批量测试", primary=True, tooltip="快捷键 Ctrl+Shift+Enter")
        self.batch_btn.clicked.connect(self._start_batch)
        self.pause_btn = make_button("暂停", tooltip="快捷键 F9")
        self.pause_btn.clicked.connect(self._pause)
        self.resume_btn = make_button("继续", tooltip="快捷键 F9")
        self.resume_btn.clicked.connect(self._resume)
        self.skip_btn = make_button("跳过当前")
        self.skip_btn.clicked.connect(self._skip_current)
        self.stop_btn = make_button("停止", danger=True)
        self.stop_btn.clicked.connect(self._stop_clicked)
        self.preflight_btn = make_button("执行前自检", tooltip="检查 adb / 设备 / 拨测号码 / 通话状态")
        self.preflight_btn.clicked.connect(self._preflight_clicked)
        for widget in (
            self.single_btn,
            self.batch_btn,
            self.preflight_btn,
            self.pause_btn,
            self.resume_btn,
            self.skip_btn,
            self.stop_btn,
        ):
            buttons.addWidget(widget)
        buttons.addStretch(1)
        card.add_layout(buttons)

        tools = QHBoxLayout()
        tools.setSpacing(8)
        self.preflight_check = QCheckBox("开始前自动自检")
        self.preflight_check.setChecked(True)
        tools.addWidget(self.preflight_check)
        self.test_dial_btn = make_button("试拨一次", tooltip="直接拨打上面的号码，确认手机侧可以正常拨号")
        self.test_dial_btn.clicked.connect(self._test_dial)
        self.hangup_btn = make_button("挂断", tooltip="向手机发送挂断键（ENDCALL）")
        self.hangup_btn.clicked.connect(self._hangup)
        tools.addWidget(self.test_dial_btn)
        tools.addWidget(self.hangup_btn)
        tools.addStretch(1)
        card.add_layout(tools)

        self.status_label = QLabel("就绪：请选择工程与点位")
        self.status_label.setObjectName("cardHint")
        self.status_label.setWordWrap(True)
        card.add(self.status_label)
        self.preflight_label = QLabel("执行前自检：尚未运行")
        self.preflight_label.setObjectName("cardHint")
        self.preflight_label.setWordWrap(True)
        card.add(self.preflight_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        card.add(self.progress_bar)
        self._set_running(False)
        return card

    def _on_ping_host_picked(self, index: int) -> None:
        """下拉项文本是「IP（说明）」，这里只把 IP 填进输入框，说明不能进 ping 命令。"""
        host = self.ping_host_combo.itemData(index)
        if isinstance(host, str) and host:
            self.ping_host_combo.setEditText(host)

    def _build_points_card(self) -> Card:
        card = Card("点位列表", "双击可在地图上定位；选中点位会同步高亮地图标记，批量范围支持当前列表/全部楼层/未完成/失败")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.check_all_btn = make_button("全选当前列表")
        self.check_all_btn.clicked.connect(lambda: self._set_all_checked(True))
        self.uncheck_all_btn = make_button("清空勾选")
        self.uncheck_all_btn.clicked.connect(lambda: self._set_all_checked(False))
        row.addWidget(self.check_all_btn)
        row.addWidget(self.uncheck_all_btn)
        row.addWidget(QLabel("批量范围"))
        self.batch_range_combo = QComboBox()
        self.batch_range_combo.addItem("勾选点位（无勾选=当前列表）", "checked")
        self.batch_range_combo.addItem("当前列表全部", "visible")
        self.batch_range_combo.addItem("全部楼层", "all")
        self.batch_range_combo.addItem("未完成点位", "unfinished")
        self.batch_range_combo.addItem("失败点位", "failed")
        self.batch_range_combo.setMinimumWidth(210)
        row.addWidget(self.batch_range_combo)
        self.points_info = QLabel("—")
        self.points_info.setObjectName("cardHint")
        row.addWidget(self.points_info, 1)
        card.add_layout(row)

        self.point_table = QTableWidget(0, 8)
        self.point_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.point_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.point_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.point_table.setAlternatingRowColors(True)
        self.point_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.point_table,
            ["测", "楼层", "点位", "状态", "进度", "RSRP", "SINR", "GPS坐标"],
            [34, 44, 120, 62, 175, 56, 48, 150],
        )
        self.point_table.itemSelectionChanged.connect(self._show_point_detail)
        self.point_table.itemDoubleClicked.connect(self._on_point_row_double_clicked)
        card.add(self.point_table)

        self.detail_view = QPlainTextEdit()
        self.detail_view.setReadOnly(True)
        self.detail_view.setMaximumBlockCount(200)
        self.detail_view.setMinimumHeight(110)
        self.detail_view.setMaximumHeight(150)
        self.detail_view.setPlaceholderText("选中一个点位后显示：采样统计 / Ping / 速率 / 语音拨测逐条结果")
        card.add(self.detail_view)
        return card

    def _build_map_card(self) -> Card:
        """只读平面图：点标记=选中列表行，选中列表行=高亮标记（布点仍在「地图布点」页）。"""
        card = Card(
            "平面图",
            "只读：点击图上点位可选中列表行，选中列表行会高亮对应标记，双击行定位到图。"
            "滚轮缩放 · 中键拖动 · 双击空白适应窗口",
        )
        tools = QHBoxLayout()
        tools.setSpacing(6)
        tools.addWidget(QLabel("楼层"))
        self.map_floor_combo = QComboBox()
        self.map_floor_combo.setMinimumWidth(120)
        self.map_floor_combo.currentIndexChanged.connect(self._on_map_floor_changed)
        tools.addWidget(self.map_floor_combo)
        self.map_fit_btn = make_button("适应窗口")
        self.map_fit_btn.clicked.connect(lambda: self.map_canvas.fit_to_window())
        self.map_zoom_in_btn = make_button("放大")
        self.map_zoom_in_btn.clicked.connect(lambda: self.map_canvas.zoom_in())
        self.map_zoom_out_btn = make_button("缩小")
        self.map_zoom_out_btn.clicked.connect(lambda: self.map_canvas.zoom_out())
        for widget in (self.map_fit_btn, self.map_zoom_in_btn, self.map_zoom_out_btn):
            tools.addWidget(widget)
        tools.addStretch(1)
        card.add_layout(tools)

        self.map_canvas = MapCanvas()
        self.map_canvas.set_edit_mode(False)  # 执行页不能拖动标记：坐标只在「地图布点」页修改
        self.map_canvas.set_place_mode(False)
        self.map_canvas.marker_clicked.connect(self._on_map_marker_clicked)
        self.map_canvas.setToolTip("点位颜色=测试状态；布局调整请到「采样点配置 → 地图布点」页")
        card.add(self.map_canvas)
        self.map_info = QLabel("请选择工程")
        self.map_info.setObjectName("cardHint")
        self.map_info.setWordWrap(True)
        card.add(self.map_info)
        return card

    def _build_log_card(self) -> Card:
        card = Card("执行日志", "每一步都会写库；断点续测只补未完成的步骤")
        tools = QHBoxLayout()
        tools.setSpacing(8)
        self.copy_log_btn = make_button("复制日志")
        self.copy_log_btn.clicked.connect(self._copy_log)
        self.save_log_btn = make_button("保存日志")
        self.save_log_btn.clicked.connect(self._save_log)
        self.clear_log_btn = make_button("清空日志")
        self.clear_log_btn.clicked.connect(self._clear_log)
        self.export_btn = make_button("导出结果…", primary=True)
        self.export_btn.clicked.connect(self._export_summary)
        tools.addWidget(self.copy_log_btn)
        tools.addWidget(self.save_log_btn)
        tools.addWidget(self.clear_log_btn)
        tools.addStretch(1)
        tools.addWidget(self.export_btn)
        card.add_layout(tools)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        self.log_view.setPlaceholderText("选择点位后点击「测试当前点位」或「开始批量测试」")
        card.add(self.log_view)
        return card

    # ------------------------------------------------------------------
    # 工程 / 楼层 / 点位
    # ------------------------------------------------------------------
    def reload_projects(self) -> None:
        previous = self._project_id
        if previous is None:
            previous = self._preferred_project_id
        self._preferred_project_id = None
        try:
            rows = self.context.project_service.list_projects()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "自动化测试", exc)
            return
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        self.project_combo.addItem("请选择工程", None)
        for row in rows:
            label = (
                f"{row['project_no']} · {row['site_name']}"
                f"（{label_of(PROJECT_STATUS, row['status'], str(row['status']))}）"
            )
            self.project_combo.addItem(label, int(row["project_id"]))
        index = self.project_combo.findData(previous) if previous is not None else -1
        self.project_combo.setCurrentIndex(index if index >= 0 else 0)
        self.project_combo.blockSignals(False)
        self._on_project_changed()

    def set_project(self, project_id: int) -> None:
        index = self.project_combo.findData(int(project_id))
        if index < 0:
            self.reload_projects()
            index = self.project_combo.findData(int(project_id))
        if index >= 0:
            self.project_combo.blockSignals(True)
            self.project_combo.setCurrentIndex(index)
            self.project_combo.blockSignals(False)
            self._on_project_changed()

    def _on_project_changed(self, _index: int = -1) -> None:
        data = self.project_combo.currentData()
        self._project_id = int(data) if data is not None else None
        self._fill_floors(restore_saved=True)
        self._map_follow_header = True  # 换工程后地图跟随顶部楼层
        try:
            self.refresh_points()
        finally:
            self._map_follow_header = False
        if self._project_id is not None:
            self.project_changed.emit(self._project_id)
        self.context_changed.emit()

    def _fill_floors(self, *, restore_saved: bool = False) -> None:
        current = None if restore_saved else self.floor_combo.currentData()
        if current is None and self._project_id is not None:
            settings = self.context.settings
            if settings is not None:
                current = settings.value(f"execution/floor/{self._project_id}", None)
        floors: list[str] = []
        if self._project_id is not None:
            try:
                floors = [
                    str(item["floor"])
                    for item in self.context.point_service.floor_stats(self._project_id)
                    if item["floor"]
                ]
            except Exception:  # noqa: BLE001
                floors = []
        self.floor_combo.blockSignals(True)
        self.floor_combo.clear()
        self.floor_combo.addItem("全部楼层", None)
        for floor in floors:
            self.floor_combo.addItem(floor, floor)
        index = self.floor_combo.findData(current)
        self.floor_combo.setCurrentIndex(index if index >= 0 else 0)
        self.floor_combo.blockSignals(False)

    def _on_floor_changed(self, _index: int = -1) -> None:
        settings = self.context.settings
        if settings is not None and self._project_id is not None:
            floor = self.floor_combo.currentData()
            settings.set_value(f"execution/floor/{self._project_id}", "" if floor is None else str(floor))
        self._map_follow_header = True  # 顶部楼层变了，地图跟着切到同楼层（若有图）
        try:
            self.refresh_points()
        finally:
            self._map_follow_header = False
        self.context_changed.emit()

    def refresh_points(self) -> None:
        previous_checked = self._checked_ids()
        self.point_table.blockSignals(True)
        self.point_table.setRowCount(0)
        self._rows = {}
        self._progress = {}
        if self._project_id is None:
            self.points_info.setText("请选择工程")
            self.point_table.blockSignals(False)
            self.detail_view.clear()
            self._refresh_map()
            return
        floor = self.floor_combo.currentData()
        try:
            rows = self.context.query_service.point_list(self._project_id, floor)
        except Exception as exc:  # noqa: BLE001
            self.point_table.blockSignals(False)
            show_error(self, "点位列表", exc)
            return
        service = self.context.execution_service
        try:
            self._progress = service.progress_map(self._project_id) if service is not None else {}
        except Exception:  # noqa: BLE001 - 进度展示失败不影响列表
            self._progress = {}
        loops = self.loops_spin.value()
        self._rows = {int(row["point_id"]): row for row in rows}
        self.point_table.setRowCount(len(rows))
        done = 0
        for row_index, row in enumerate(rows):
            point_id = int(row["point_id"])
            status = str(row["test_status"] or "pending")
            state = self._progress.get(point_id)
            progress_text = (
                service.progress_text(state, loops) if service is not None and state is not None else "—"
            )
            rsrp = row["rsrp_avg"]
            sinr = row["sinr_avg"]
            keys = row.keys()
            latitude = row["gnss_latitude"] if "gnss_latitude" in keys else None
            longitude = row["gnss_longitude"] if "gnss_longitude" in keys else None
            values = [
                str(row["floor"] or ""),
                str(row["point_name"] or ""),
                label_of(POINT_STATUS, status, status),
                progress_text,
                "—" if rsrp is None else f"{float(rsrp):g}",
                "—" if sinr is None else f"{float(sinr):g}",
                format_coord(latitude, longitude),
            ]
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            check.setCheckState(Qt.Checked if point_id in previous_checked else Qt.Unchecked)
            check.setData(Qt.UserRole, point_id)
            self.point_table.setItem(row_index, 0, check)
            for column, text in enumerate(values, start=1):
                item = QTableWidgetItem(text)
                if column == 1:
                    item.setData(Qt.UserRole, point_id)
                if column == 3:
                    item.setForeground(QColor(_STATUS_COLORS.get(status, "#334155")))
                if column == 5 and rsrp is not None:
                    value = float(rsrp)
                    color = "#16a34a" if value >= -95 else "#d97706" if value >= -105 else "#dc2626"
                    item.setForeground(QColor(color))
                if column == 6 and sinr is not None:
                    value = float(sinr)
                    item.setForeground(QColor("#dc2626" if value <= 0 else "#334155"))
                if column == 7:
                    self._decorate_gps_item(item, row)
                self.point_table.setItem(row_index, column, item)
            if status == "done":
                done += 1
        self.point_table.blockSignals(False)
        self.points_info.setText(
            f"当前列表 {len(rows)} 个点位，已完成 {done} 个；勾选后按所选范围批量执行"
        )
        self._refresh_map()  # 先重画标记，再让详情把当前选中行同步到图上
        self._show_point_detail()

    def _set_all_checked(self, checked: bool) -> None:
        for row in range(self.point_table.rowCount()):
            item = self.point_table.item(row, 0)
            if item is not None:
                item.setCheckState(Qt.Checked if checked else Qt.Unchecked)

    def _checked_ids(self) -> set[int]:
        result: set[int] = set()
        for row in range(self.point_table.rowCount()):
            item = self.point_table.item(row, 0)
            if item is not None and item.checkState() == Qt.Checked:
                value = item.data(Qt.UserRole)
                if value is not None:
                    result.add(int(value))
        return result

    def _visible_ids(self) -> list[int]:
        result: list[int] = []
        for row in range(self.point_table.rowCount()):
            item = self.point_table.item(row, 0)
            if item is not None:
                value = item.data(Qt.UserRole)
                if value is not None:
                    result.append(int(value))
        return result

    def _current_point_id(self) -> int | None:
        row = self.point_table.currentRow()
        if row < 0:
            return None
        item = self.point_table.item(row, 0)
        if item is None:
            return None
        value = item.data(Qt.UserRole)
        return int(value) if value is not None else None

    def _batch_targets(self) -> list[int]:
        """按下拉框范围挑选点位；全部楼层查询全库，其余使用当前列表。"""
        mode = str(self.batch_range_combo.currentData() or "checked")
        if self._project_id is None:
            return []
        visible = self._visible_ids()
        if mode == "checked":
            checked = self._checked_ids()
            return [point_id for point_id in visible if point_id in checked] or visible
        if mode == "visible":
            return visible
        try:
            all_rows = self.context.query_service.point_list(self._project_id, None)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "批量范围", exc)
            return []
        rows = {int(row["point_id"]): row for row in all_rows}
        if mode == "all":
            return list(rows.keys())
        if mode == "unfinished":
            return [
                point_id
                for point_id, row in rows.items()
                if str(row["test_status"] or "pending") in ("pending", "testing", "failed")
            ]
        if mode == "failed":
            return [point_id for point_id, row in rows.items() if str(row["test_status"]) == "failed"]
        return visible

    def _show_point_detail(self) -> None:
        if not hasattr(self, "detail_view"):
            return
        point_id = self._current_point_id()
        if point_id is None:
            self.detail_view.clear()
            self._sync_map_selection()
            self.context_changed.emit()
            return
        try:
            detail = self.context.query_service.point_detail(point_id)
            voice_rows = self.context.query_service.voice_calls(point_id)
            performance = self.context.query_service.performance(point_id) or {}
        except Exception as exc:  # noqa: BLE001 - 详情失败不影响列表
            self.detail_view.setPlainText(f"读取点位详情失败：{exc}")
            return
        status = label_of(POINT_STATUS, detail.get("test_status"), str(detail.get("test_status") or ""))
        lines = [
            f"{detail.get('floor') or '—'}  {detail.get('point_name') or '—'}    状态：{status}",
            (
                f"射频：{int(detail.get('serving_sample_cnt') or 0)} 条采样，"
                f"RSRP 均值/最小/最大 {self._num(detail.get('rsrp_avg'))} / "
                f"{self._num(detail.get('rsrp_min'))} / {self._num(detail.get('rsrp_max'))} dBm，"
                f"RSRQ {self._num(detail.get('rsrq_avg'))} dB，SINR {self._num(detail.get('sinr_avg'))} dB"
            ),
            (
                f"性能：Ping {self._num(performance.get('ping_avg'))} ms，"
                f"丢包 {self._num(performance.get('ping_loss'))} %，"
                f"下载 {self._num(performance.get('download_speed'))} Mbps，"
                f"上传 {self._num(performance.get('upload_speed'))} Mbps"
            ),
            self._gnss_line(point_id),
            self._photo_line(point_id),
        ]
        stats = dict(detail.get("voice") or {})
        lines.append(
            f"语音：{int(stats.get('call_cnt') or 0)} 次，接通 {int(stats.get('connected_cnt') or 0)}，"
            f"掉话 {int(stats.get('dropped_cnt') or 0)}，平均 MOS {self._num(stats.get('avg_mos'), '')}"
        )
        if not voice_rows:
            lines.append("  （暂无拨测明细）")
        for row in voice_rows:
            result = label_of(CALL_RESULT, row["call_result"], str(row["call_result"] or ""))
            lines.append(
                f"  #{row['call_index']}  {str(row['test_time'] or '')[-8:]}  "
                f"{self._num(row['call_duration'])}s  MOS {self._num(row['call_quality'], '')}  {result}"
            )
        neighbor = dict(detail.get("neighbor") or {})
        if neighbor:
            lines.append(
                f"邻区：同频 {neighbor.get('same_freq_cnt', 0)} 条 / 异频 {neighbor.get('diff_freq_cnt', 0)} 条 / "
                f"切换候选 {neighbor.get('handover_cnt', 0)} 条；事件 {detail.get('event_cnt', 0)} 条"
            )
        self.detail_view.setPlainText("\n".join(lines))
        self._sync_map_selection()
        self.context_changed.emit()

    @staticmethod
    def _num(value: object, unit: str = "") -> str:
        if value is None or value == "":
            return "—"
        if isinstance(value, float):
            return f"{value:g}{unit}"
        return f"{value}{unit}"

    def _decorate_gps_item(self, item: QTableWidgetItem, row: sqlite3.Row) -> None:
        """GPS 坐标列：有定位显示青色 + 定位时间/卫星数/精度，没定位显示灰色并说明原因。"""
        keys = row.keys()
        if (
            "gnss_latitude" not in keys
            or row["gnss_latitude"] is None
            or row["gnss_longitude"] is None
        ):
            item.setForeground(QColor("#9ca3af"))
            item.setToolTip(
                "本点位暂无 GPS 坐标：点位测试时由手机采集"
                "（需辅助 APK v1.2+ 且手机已定位，坐标入库后自动显示）"
            )
            return
        item.setForeground(QColor("#0f766e"))
        parts: list[str] = []
        fix_time = row["gnss_fix_time"] if "gnss_fix_time" in keys else None
        if not fix_time and "gnss_sample_time" in keys:
            fix_time = row["gnss_sample_time"]
        if fix_time:
            parts.append(f"定位时间 {fix_time}")
        satellites = row["satellite_count"] if "satellite_count" in keys else None
        if satellites:
            parts.append(f"卫星 {satellites} 颗")
        used = row["gnss_used"] if "gnss_used" in keys else None
        if used:
            parts.append(f"参与定位 {used} 颗")
        accuracy = row["gnss_accuracy"] if "gnss_accuracy" in keys else None
        if accuracy is not None:
            parts.append(f"水平精度 {float(accuracy):g} m")
        item.setToolTip(" · ".join(parts) or "已记录 GPS 坐标")

    def _gnss_line(self, point_id: int) -> str:
        """点位详情里的定位行：显示入库的绝对坐标，没采到就说明原因，绝不显示 0,0。"""
        try:
            gnss = self.context.query_service.point_gnss(point_id) or {}
        except Exception:  # noqa: BLE001 - 定位展示失败不影响详情
            gnss = {}
        if not gnss:
            return "定位：未采集（点位测试时由手机采集，需辅助 APK v1.2+ 且手机已定位）"
        parts: list[str] = []
        if gnss.get("altitude") is not None:
            parts.append(f"海拔 {float(gnss['altitude']):g} m")
        if gnss.get("accuracy_h") is not None:
            parts.append(f"水平精度 {float(gnss['accuracy_h']):g} m")
        satellites = gnss.get("satellite_count")
        used = gnss.get("used_in_fix")
        if satellites:
            parts.append(f"卫星 {satellites} 颗" + (f"/参与定位 {used}" if used else ""))
        if gnss.get("fix_time") or gnss.get("sample_time"):
            parts.append(f"定位时间 {gnss.get('fix_time') or gnss.get('sample_time')}")
        suffix = "（" + "，".join(parts) + "）" if parts else ""
        return f"定位：{format_coord(gnss.get('latitude'), gnss.get('longitude'))}{suffix}"

    def _photo_line(self, point_id: int) -> str:
        """点位详情里的四周照片行：显示张数、方向与哈希前缀；没拍就说明入口。"""
        try:
            photos = self.context.query_service.point_photos(point_id)
        except Exception:  # noqa: BLE001 - 照片展示失败不影响详情
            photos = []
        if not photos:
            return "四周照片：未采集（可在「执行参数」勾选「采集四周照片」后重测）"
        labels = "、".join(
            label_of(PHOTO_DIRECTION, str(photo.get("direction")), str(photo.get("direction") or ""))
            for photo in photos
        )
        digest = str(photos[0].get("sha256") or "")[:12]
        folder = str(photos[0].get("file_path") or "").rsplit("/", 1)[0]
        text = f"四周照片：{len(photos)} 张（{labels}），SHA-256 {digest}…"
        if folder:
            text += f"，目录 {folder}"
        return text

    # ------------------------------------------------------------------
    # 平面图（只读）：列表 <-> 地图双向联动
    # ------------------------------------------------------------------
    def _with_map_floors(self) -> dict[str, int]:
        """楼层 -> map_id（只取有平面图的楼层）。"""
        if self._project_id is None:
            return {}
        try:
            return dict(self.context.map_service.floors_with_map(self._project_id))
        except Exception:  # noqa: BLE001 - 地图只是辅助视图，读不到不影响执行
            return {}

    def _fill_map_floors(self, preferred: str | None = None) -> None:
        """刷新地图楼层下拉：只列有平面图的楼层。

        优先用 ``preferred``（顶部楼层切换后跟随），否则保持当前选择，
        最后才回退到有图的第一层。
        """
        with_map = self._with_map_floors()
        current = preferred if preferred in with_map else self.map_floor_combo.currentData()
        if current not in with_map:
            header_floor = self.floor_combo.currentData()
            current = header_floor if header_floor in with_map else None
        if current is None and with_map:
            current = sorted(with_map)[0]
        self.map_floor_combo.blockSignals(True)
        self.map_floor_combo.clear()
        if not with_map:
            self.map_floor_combo.addItem("暂无平面图", None)
        else:
            for floor in sorted(with_map):
                self.map_floor_combo.addItem(f"{floor}（有图）", floor)
        index = self.map_floor_combo.findData(current) if current is not None else -1
        self.map_floor_combo.setCurrentIndex(max(index, 0))
        self.map_floor_combo.blockSignals(False)

    def _on_map_floor_changed(self, _index: int = -1) -> None:
        self._refresh_map()

    def _show_map_empty(self, text: str) -> None:
        """清空底图与标记（已经是空状态时不重置视图）。"""
        if self._map_shown_id is not None:
            self.map_canvas.set_map(None)
            self._map_shown_id = None
        self.map_info.setText(text)

    def _refresh_map(self) -> None:
        """重建地图卡片：底图按 map_id 缓存 QImage，标记颜色跟随测试状态。"""
        if not hasattr(self, "map_canvas"):
            return
        self._point_marker = {}
        self._marker_point = {}
        self._marker_rows = {}
        preferred = self.floor_combo.currentData() if self._map_follow_header else None
        self._fill_map_floors(preferred)
        if self._project_id is None:
            self._show_map_empty("请选择工程")
            return
        floor = self.map_floor_combo.currentData()
        if floor is None:
            self._show_map_empty(
                "该工程还没有平面图：到「采样点配置 → 地图布点」导入后，这里会显示点位"
            )
            return
        try:
            layer = self.context.map_service.floor_map(self._project_id, str(floor))
            if layer is None:
                self._show_map_empty(f"{floor} 还没有平面图")
                return
            map_id = int(layer["map_id"])
            if map_id != self._map_shown_id:
                image = self._map_images.get(map_id)
                if image is None:
                    payload = self.context.map_service.load_map_image(map_id)
                    image = qimage_from_bytes(payload.data)
                    if len(self._map_images) >= 4:  # 只缓存最近看过的几层，避免吃内存
                        self._map_images.clear()
                    self._map_images[map_id] = image
                self.map_canvas.set_map(image)
                self._map_shown_id = map_id
            marker_rows = list(self.context.map_service.markers(map_id))
            progress = self.context.map_service.marker_progress(self._project_id, str(floor))
        except Exception as exc:  # noqa: BLE001 - 地图失败只提示，不打断执行
            self._show_map_empty(f"平面图加载失败：{exc}")
            return
        visuals: list[MarkerVisual] = []
        for row in marker_rows:
            point_id = int(row["point_id"])
            marker_id = int(row["marker_id"])
            status = str(row["test_status"] or "pending")
            self._point_marker[point_id] = marker_id
            self._marker_point[marker_id] = point_id
            self._marker_rows[marker_id] = row
            detail = self._rows.get(point_id)
            visuals.append(
                MarkerVisual(
                    marker_id=marker_id,
                    label=str(row["point_name"]),
                    x_norm=float(row["x_norm"]),
                    y_norm=float(row["y_norm"]),
                    color=_STATUS_COLORS.get(status, "#2563eb"),
                    tooltip=(
                        f"{row['point_floor']} {row['point_name']}\n"
                        f"状态：{label_of(POINT_STATUS, status, status)}\n"
                        f"RSRP {self._num(detail['rsrp_avg'] if detail is not None else None)} dBm"
                        f" / SINR {self._num(detail['sinr_avg'] if detail is not None else None)} dB\n"
                        "点击可选中该点位"
                    ),
                )
            )
        self.map_canvas.set_markers(visuals)
        self.map_info.setText(
            f"{floor} · 已布点 {progress.placed}/{progress.total} · "
            "点击图上点位可选中并在下方查看结果；选中列表行会在图上高亮"
        )

    def _select_point_row(self, point_id: int) -> bool:
        for row in range(self.point_table.rowCount()):
            item = self.point_table.item(row, 0)
            value = item.data(Qt.UserRole) if item is not None else None
            if value is not None and int(value) == int(point_id):
                self.point_table.selectRow(row)
                return True
        return False

    def _on_map_marker_clicked(self, marker_id: int) -> None:
        """图上点标记 -> 选中对应列表行（点位在别的楼层时先把楼层切过去）。"""
        marker_id = int(marker_id)
        point_id = self._marker_point.get(marker_id)
        if point_id is None or self._syncing:
            return
        self._syncing = True
        try:
            if not self._select_point_row(point_id):
                row = self._marker_rows.get(marker_id)
                floor = str(row["point_floor"] or "") if row is not None else ""
                index = self.floor_combo.findData(floor) if floor else -1
                if index >= 0:
                    # 换楼层会重建列表和地图，之后按 point_id 重新选中
                    self.floor_combo.setCurrentIndex(index)
                    self._select_point_row(point_id)
        finally:
            self._syncing = False
        self.map_canvas.select_marker(marker_id)

    def _on_point_row_double_clicked(self, _item: Any) -> None:
        """双击列表行 -> 地图定位到该点位（点位在别的楼层时先切地图楼层）。"""
        point_id = self._current_point_id()
        if point_id is None:
            return
        marker_id = self._point_marker.get(point_id)
        if marker_id is None:
            row = self._rows.get(point_id)
            floor = str(row["floor"] or "") if row is not None else ""
            index = self.map_floor_combo.findData(floor) if floor else -1
            if index >= 0:
                self.map_floor_combo.setCurrentIndex(index)  # 触发 _refresh_map
                marker_id = self._point_marker.get(point_id)
        if marker_id is None:
            self.notify.emit("该点位还没有布点：可到「采样点配置 → 地图布点」摆放")
            return
        self.map_canvas.center_on_marker(marker_id)

    def _sync_map_selection(self) -> None:
        """列表选中 -> 图上高亮（没打开地图或该点未布点时静默跳过）。"""
        if self._syncing or not hasattr(self, "map_canvas"):
            return
        point_id = self._current_point_id()
        if point_id is None:
            self.map_canvas.scene().clearSelection()
            return
        marker_id = self._point_marker.get(point_id)
        if marker_id is not None:
            self.map_canvas.select_marker(marker_id)

    # ------------------------------------------------------------------
    # 设置持久化
    # ------------------------------------------------------------------
    def _execution_values(self) -> dict[str, Any]:
        return {
            "samples": self.samples_spin.value(),
            "sample_interval_ms": self.sample_interval_spin.value(),
            "ping_count": self.ping_count_spin.value(),
            "ping_host": self.ping_host_combo.currentText().strip(),
            "call_number": self.call_number_edit.text().strip(),
            "hold_s": self.hold_spin.value(),
            "loops": self.loops_spin.value(),
            "connect_timeout_s": self.connect_timeout_spin.value(),
            "point_interval_s": self.point_interval_spin.value(),
            "resume": self.resume_check.isChecked(),
            "upload": self.upload_check.isChecked(),
            "photos": self.photos_check.isChecked(),
            "preflight": self.preflight_check.isChecked(),
            "batch_range": str(self.batch_range_combo.currentData() or "checked"),
        }

    def _load_settings(self) -> None:
        settings = self.context.settings
        data = settings.execution() if settings is not None else {}
        if not data:
            return
        self._loading_settings = True
        try:
            number_fields = (
                ("samples", self.samples_spin, int),
                ("sample_interval_ms", self.sample_interval_spin, int),
                ("ping_count", self.ping_count_spin, int),
                ("loops", self.loops_spin, int),
                ("connect_timeout_s", self.connect_timeout_spin, int),
                ("hold_s", self.hold_spin, float),
                ("point_interval_s", self.point_interval_spin, float),
            )
            for key, widget, caster in number_fields:
                if key in data:
                    try:
                        widget.setValue(caster(data[key]))
                    except (TypeError, ValueError):
                        pass
            if isinstance(data.get("ping_host"), str):
                self.ping_host_combo.setEditText(data["ping_host"])
            if isinstance(data.get("call_number"), str):
                self.call_number_edit.setText(data["call_number"])
            if "resume" in data:
                self.resume_check.setChecked(bool(data["resume"]))
            if "upload" in data:
                self.upload_check.setChecked(bool(data["upload"]))
            if "photos" in data:
                self.photos_check.setChecked(bool(data["photos"]))
            if "preflight" in data:
                self.preflight_check.setChecked(bool(data["preflight"]))
            if data.get("batch_range"):
                index = self.batch_range_combo.findData(str(data["batch_range"]))
                if index >= 0:
                    self.batch_range_combo.setCurrentIndex(index)
        finally:
            self._loading_settings = False

    def _connect_settings_signals(self) -> None:
        for widget in (
            self.samples_spin,
            self.sample_interval_spin,
            self.ping_count_spin,
            self.loops_spin,
            self.connect_timeout_spin,
        ):
            widget.valueChanged.connect(self._schedule_settings_save)
        self.hold_spin.valueChanged.connect(self._schedule_settings_save)
        self.point_interval_spin.valueChanged.connect(self._schedule_settings_save)
        self.ping_host_combo.editTextChanged.connect(self._schedule_settings_save)
        self.call_number_edit.textChanged.connect(self._schedule_settings_save)
        self.resume_check.toggled.connect(self._schedule_settings_save)
        self.upload_check.toggled.connect(self._schedule_settings_save)
        self.photos_check.toggled.connect(self._schedule_settings_save)
        self.preflight_check.toggled.connect(self._schedule_settings_save)
        self.batch_range_combo.currentIndexChanged.connect(self._schedule_settings_save)

    def _schedule_settings_save(self, *_args: object) -> None:
        if self._loading_settings:
            return
        self._settings_timer.start()

    def _save_settings(self) -> None:
        if self._loading_settings:
            return
        settings = self.context.settings
        if settings is not None:
            settings.save_execution(self._execution_values())
            settings.sync()

    def _save_splitter(self, *_args: object) -> None:
        settings = self.context.settings
        if settings is not None and hasattr(self, "splitter"):
            settings.save_splitter("execution", self.splitter.sizes())

    # ------------------------------------------------------------------
    # 启动 / 控制
    # ------------------------------------------------------------------
    def _options(self) -> TestOptions:
        return TestOptions(
            sample_count=self.samples_spin.value(),
            sample_interval_ms=self.sample_interval_spin.value(),
            ping_count=self.ping_count_spin.value(),
            ping_host=self.ping_host_combo.currentText().strip(),
            call_number=self.call_number_edit.text().strip(),
            call_hold_s=self.hold_spin.value(),
            call_loops=self.loops_spin.value(),
            call_connect_timeout_s=self.connect_timeout_spin.value(),
            point_interval_s=self.point_interval_spin.value(),
            resume=self.resume_check.isChecked(),
            measure_upload=self.upload_check.isChecked(),
            capture_photos=self.photos_check.isChecked(),
        )

    def start_current(self) -> None:
        """快捷键 / 托盘入口：测试当前点位。"""
        self._start_single()

    def start_batch(self) -> None:
        """快捷键 / 托盘入口：按当前范围批量测试。"""
        self._start_batch()

    def toggle_pause(self) -> None:
        if not self._running:
            return
        if self.control is not None and self.control.paused:
            self._resume()
        else:
            self._pause()

    def _start_single(self) -> None:
        if self._project_id is None:
            show_error(self, "单点测试", "请先选择工程")
            return
        point_id = self._current_point_id()
        if point_id is None:
            checked = self._checked_ids()
            if len(checked) == 1:
                point_id = next(iter(checked))
        if point_id is None:
            show_error(self, "单点测试", "请先在点位表中选中一行（或只勾选一个点位）")
            return
        self._start([point_id], batch=False)

    def _start_batch(self) -> None:
        if self._project_id is None:
            show_error(self, "批量测试", "请先选择工程")
            return
        if not self._visible_ids():
            show_error(self, "批量测试", "当前列表没有点位，请先在「采样点配置」页初始化点位")
            return
        targets = self._batch_targets()
        if not targets:
            show_error(self, "批量测试", "所选范围内没有点位（可切换到全部楼层 / 未完成点位再试）")
            return
        self._start(targets, batch=True)

    def _start(self, point_ids: list[int], *, batch: bool) -> None:
        if self._running:
            show_error(self, "自动化测试", "已有测试正在执行，请先停止或等待完成")
            return
        if self._preflight_busy:
            show_error(self, "自动化测试", "正在执行前自检，请稍候")
            return
        if self._project_id is None:
            return
        options = self._options()
        if not options.call_number:
            show_error(self, "自动化测试", "请填写语音拨测号码（例如 10086）")
            return
        project_id = int(self._project_id)
        if self.preflight_check.isChecked():
            self._begin_preflight(project_id, point_ids, batch, options, start_after=True)
        else:
            self._launch(project_id, point_ids, batch, options)

    # ------------------------------------------------------------------
    # 执行前自检
    # ------------------------------------------------------------------
    def _preflight_job(self, point_ids: list[int], options: TestOptions) -> Any:
        return run_preflight(
            self.context.execution_service,
            point_count=len(point_ids),
            call_number=str(options.call_number or ""),
            voice_loops=int(options.call_loops or 1),
            ping_host=str(options.ping_host or ""),
            capture_photos=bool(options.capture_photos),
        )

    def _begin_preflight(
        self,
        project_id: int,
        point_ids: list[int],
        batch: bool,
        options: TestOptions,
        *,
        start_after: bool,
    ) -> None:
        self._preflight_busy = True
        self._set_start_buttons(False)
        self.preflight_label.setStyleSheet("color:#1d4ed8;")
        self.preflight_label.setText("执行前自检：正在检查 adb / 设备 / 拨测号码 / 通话状态…")
        self.status_label.setText("正在执行前自检…")

        def done(report: object) -> None:
            self._preflight_busy = False
            self._set_start_buttons(not self._running)
            if not isinstance(report, PreflightReport):
                self.preflight_label.setStyleSheet("color:#b91c1c;")
                self.preflight_label.setText("执行前自检失败：返回结果格式异常")
                return
            self.preflight_label.setText("执行前自检：" + report.summary())
            self.preflight_label.setStyleSheet("color:#15803d;" if report.ok else "color:#b91c1c;")
            self._append_log(report.as_text())
            if not start_after:
                return
            if report.blocking_issues:
                dialog = PreflightDialog(report, self)
                if not dialog.exec_and_check():
                    self.status_label.setText("已取消执行：请按自检提示处理后再开始")
                    return
            self._launch(project_id, point_ids, batch, options)

        def failed(exc: object) -> None:
            self._preflight_busy = False
            self._set_start_buttons(not self._running)
            self.preflight_label.setStyleSheet("color:#b91c1c;")
            self.preflight_label.setText(f"执行前自检失败：{exc}")
            self.status_label.setText(f"执行前自检失败：{exc}")

        self.runner.submit(
            lambda: self._preflight_job(point_ids, options),
            done,
            failed,
            name="preflight",
        )

    def _preflight_clicked(self) -> None:
        if self._running or self._preflight_busy:
            return
        if self._project_id is None:
            show_error(self, "执行前自检", "请先选择工程")
            return
        options = self._options()
        targets = self._batch_targets() or self._visible_ids()
        self._begin_preflight(int(self._project_id), targets, True, options, start_after=False)

    def _launch(
        self,
        project_id: int,
        point_ids: list[int],
        batch: bool,
        options: TestOptions,
    ) -> None:
        if self._running:
            return
        service = self.context.execution_service
        if service is None:
            show_error(
                self,
                "自动化测试",
                self.context.collect_error or "采集服务不可用：请先连接手机并确认 adb 可用",
            )
            return
        if not options.call_number:
            show_error(self, "自动化测试", "请填写语音拨测号码（例如 10086）")
            return
        targets = list(point_ids)
        control = RunControl()
        self.control = control
        self._running = True
        self._set_running(True)
        self.log_view.clear()
        self.progress_bar.setValue(0)
        self.status_label.setText(f"开始执行 {len(targets)} 个点位…")
        self._append_log(
            f"开始{'批量' if batch else '单点'}测试：{len(targets)} 个点位，"
            f"采样 {options.sample_count} 次 / 间隔 {options.sample_interval_ms}ms，"
            f"拨测 {options.call_loops} 次 × {options.call_hold_s:g}s，"
            f"四周照片{'开' if options.capture_photos else '关'}"
        )
        self.run_state_changed.emit(True, f"正在执行 {len(targets)} 个点位")

        def job() -> Any:
            return service.run_points(
                project_id,
                point_ids=targets,
                options=options,
                control=control,
                on_progress=self._emit_progress,
                quality_provider=self._quality_provider,
            )

        self.runner.submit(job, self._on_run_done, self._on_run_error, name="auto_test")

    # ------------------------------------------------------------------
    def _pause(self) -> None:
        if self.control is not None and self._running:
            self.control.pause()
            self._append_log("已暂停：当前步骤结束后不会再开始下一步")
            self.status_label.setText("已暂停（可点「继续」或「跳过当前」）")

    def _resume(self) -> None:
        if self.control is not None and self._running:
            self.control.resume()
            self._append_log("已继续")
            self.status_label.setText("继续执行…")

    def _skip_current(self) -> None:
        if self.control is not None and self._running:
            self.control.request_skip()
            self._append_log("已请求跳过当前点位（当前步骤结束后生效）")
            self.status_label.setText("正在跳过当前点位…")

    def _stop_clicked(self) -> None:
        if self.control is not None and self._running:
            self.control.request_stop()
            if self._quality_dialog is not None:
                self._quality_dialog.reject()
            self._append_log("已请求停止：当前步骤结束后退出，已完成数据保留")
            self.status_label.setText("正在停止…")

    # ------------------------------------------------------------------
    # 试拨 / 挂断 / 日志 / 导出
    # ------------------------------------------------------------------
    def _voice_dialer(self) -> Any:
        service = self.context.execution_service
        dialer = getattr(service, "voice_dialer", None) if service is not None else None
        if dialer is None or not hasattr(dialer, "dial") or not hasattr(dialer, "hangup"):
            show_error(self, "语音拨测", "语音拨测通道不可用：请先连接手机并确认 adb 可用")
            return None
        return dialer

    def _test_dial(self) -> None:
        if self._running:
            show_error(self, "试拨", "测试执行中不能试拨，请先停止")
            return
        number = self.call_number_edit.text().strip()
        if not number:
            show_error(self, "试拨", "请先填写拨测号码")
            return
        dialer = self._voice_dialer()
        if dialer is None:
            return
        self.test_dial_btn.setEnabled(False)
        self.status_label.setText(f"正在试拨 {number}…")

        def done(ok: object) -> None:
            self.test_dial_btn.setEnabled(not self._running)
            if bool(ok):
                self._append_log(f"试拨已发起：{number}（请确认手机侧拨号成功）")
                self.notify.emit(f"试拨已发起：{number}")
                self.attention.emit(f"试拨已发起：{number}")
            else:
                error = str(getattr(dialer, "last_error", "") or "拨号命令失败")
                self._append_log(f"试拨失败：{error}")
                show_error(self, "试拨", error)

        def failed(exc: object) -> None:
            self.test_dial_btn.setEnabled(not self._running)
            self._append_log(f"试拨失败：{exc}")
            show_error(self, "试拨", exc)

        self.runner.submit(lambda: dialer.dial(number), done, failed, name="test_dial")

    def _hangup(self) -> None:
        if self._running:
            show_error(self, "挂断", "测试执行中由「停止」自动挂断，请勿手动挂断")
            return
        dialer = self._voice_dialer()
        if dialer is None:
            return
        self.hangup_btn.setEnabled(False)
        self.status_label.setText("正在发送挂断…")

        def done(ok: object) -> None:
            self.hangup_btn.setEnabled(not self._running)
            if bool(ok):
                self._append_log("已发送挂断键")
                self.notify.emit("已发送挂断键")
            else:
                error = str(getattr(dialer, "last_error", "") or "挂断命令失败")
                self._append_log(f"挂断失败：{error}")
                show_error(self, "挂断", error)

        def failed(exc: object) -> None:
            self.hangup_btn.setEnabled(not self._running)
            show_error(self, "挂断", exc)

        self.runner.submit(lambda: dialer.hangup(), done, failed, name="hangup")

    def _copy_log(self) -> None:
        text = self.log_view.toPlainText()
        if not text:
            self.notify.emit("执行日志为空，没有可复制内容")
            return
        QApplication.clipboard().setText(text)
        self.notify.emit("执行日志已复制到剪贴板")

    def _save_log(self) -> None:
        text = self.log_view.toPlainText()
        if not text:
            self.notify.emit("执行日志为空，没有可保存内容")
            return
        path = choose_export_path(
            self,
            self.context.settings,
            "执行日志",
            "txt",
            caption="保存执行日志",
        )
        if path is None:
            return
        try:
            path.write_text(text, encoding="utf-8-sig")
        except OSError as exc:
            show_error(self, "保存日志", exc)
            return
        self.notify.emit(f"执行日志已保存：{path}")

    def _clear_log(self) -> None:
        if not self.log_view.toPlainText():
            return
        if not confirm(self, "清空日志", "确定清空当前执行日志？此操作不会删除数据库结果。"):
            return
        self.log_view.clear()

    def _export_summary(self) -> None:
        if self._project_id is None:
            show_error(self, "导出结果", "请先选择工程")
            return
        dialog = ExportCenterDialog(
            self.context,
            self._project_id,
            preselected=("summary",),
            parent=self,
        )
        dialog.notify.connect(self.notify)
        dialog.exec_()
        if dialog.exported_files:
            self._append_log(
                f"已通过导出中心导出 {len(dialog.exported_files)} 个文件："
                f"{dialog.exported_dir}"
            )

    # ------------------------------------------------------------------
    # 后台回调 / 人工质量
    # ------------------------------------------------------------------
    def _emit_progress(self, progress: TestProgress) -> None:
        """工作线程回调：只发信号，界面更新在主线程完成。"""
        self.progress_received.emit(progress)

    def _on_progress(self, progress: object) -> None:
        if not isinstance(progress, TestProgress):
            return
        self._append_log(progress.line())
        total = max(1, progress.point_total)
        current = max(1, progress.point_index)
        overall = ((current - 1) + max(0.0, min(100.0, progress.percent)) / 100.0) / total * 100.0
        self.progress_bar.setValue(max(0, min(100, int(round(overall)))))
        self.status_label.setText(progress.line())
        self.progress_changed.emit(progress.line())
        marker_id = self._point_marker.get(int(progress.point_id))
        if marker_id is not None:
            self.map_canvas.select_marker(marker_id)  # 正在测的点在图上亮起来

    def _on_run_done(self, outcomes: object) -> None:
        self._running = False
        self.control = None
        self._resolve_pending()
        self._set_running(False)
        items = list(outcomes) if isinstance(outcomes, (list, tuple)) else []
        done = sum(1 for item in items if getattr(item, "status", "") == "done")
        failed = sum(1 for item in items if getattr(item, "status", "") == "failed")
        skipped = sum(1 for item in items if getattr(item, "status", "") == "skipped")
        stopped = sum(1 for item in items if getattr(item, "status", "") == "stopped")
        for item in items:
            if isinstance(item, PointOutcome):
                self._append_log(item.summary())
        summary = f"本次执行：完成 {done} / 失败 {failed} / 跳过 {skipped} / 停止 {stopped}"
        if not items:
            summary = "本次执行：没有需要执行的点位（都已完成）"
        self.status_label.setText(summary)
        self._append_log(summary)
        self.progress_bar.setValue(100)
        self.refresh_points()
        self.notify.emit(summary)
        self.attention.emit("测试结束：" + summary)
        self.run_state_changed.emit(False, summary)

    def _on_run_error(self, exc: object) -> None:
        self._running = False
        self.control = None
        self._resolve_pending()
        self._set_running(False)
        self.status_label.setText(f"执行失败：{exc}")
        self._append_log(f"执行失败：{exc}")
        self.attention.emit(f"自动化测试执行失败：{exc}")
        self.run_state_changed.emit(False, f"执行失败：{exc}")

    def _quality_provider(self, index: int, call: Any) -> str:
        """工作线程调用：把弹窗请求投递到主线程并等待结果。"""
        request = QualityRequest(index, call)
        with self._pending_lock:
            self._pending.append(request)
        self.quality_requested.emit(request)
        request.done.wait(600.0)
        with self._pending_lock:
            if request in self._pending:
                self._pending.remove(request)
        return request.choice or request.suggested

    def _ask_quality(self, request: object) -> None:
        if not isinstance(request, QualityRequest) or request.done.is_set():
            return
        # 未接通 / 掉话没有人声可听，直接按客观结果记录，避免连续 5 次无效弹窗。
        if request.suggested in ("no_answer", "dropped"):
            request.choice = request.suggested
            request.done.set()
            self._append_log(
                f"第 {request.index} 次拨测质量：{VOICE_QUALITY.get(request.choice, request.choice)}（自动判定）"
            )
            return
        self.attention.emit(f"语音拨测第 {request.index} 次请选择质量")
        dialog = QualityDialog(request, self)
        self._quality_dialog = dialog
        try:
            dialog.exec_()
            request.choice = dialog.selected_code or request.suggested
            suffix = ""
            if dialog.cancelled:
                suffix = "（操作员取消，按建议值记录）"
            elif dialog.auto_selected:
                suffix = "（超时/使用建议值）"
            self._append_log(
                f"第 {request.index} 次拨测人工质量："
                f"{VOICE_QUALITY.get(request.choice, request.choice)}{suffix}"
            )
        finally:
            self._quality_dialog = None
            if not request.done.is_set():
                request.done.set()

    def _resolve_pending(self) -> None:
        with self._pending_lock:
            pending = list(self._pending)
            self._pending.clear()
        for request in pending:
            if not request.done.is_set():
                request.choice = request.suggested
                request.done.set()

    # ------------------------------------------------------------------
    def _set_running(self, running: bool) -> None:
        for widget in (
            getattr(self, "project_combo", None),
            getattr(self, "floor_combo", None),
            getattr(self, "reload_btn", None),
            getattr(self, "samples_spin", None),
            getattr(self, "sample_interval_spin", None),
            getattr(self, "ping_count_spin", None),
            getattr(self, "ping_host_combo", None),
            getattr(self, "call_number_edit", None),
            getattr(self, "hold_spin", None),
            getattr(self, "loops_spin", None),
            getattr(self, "connect_timeout_spin", None),
            getattr(self, "point_interval_spin", None),
            getattr(self, "resume_check", None),
            getattr(self, "upload_check", None),
            getattr(self, "photos_check", None),
            getattr(self, "preflight_check", None),
            getattr(self, "check_all_btn", None),
            getattr(self, "uncheck_all_btn", None),
            getattr(self, "batch_range_combo", None),
            getattr(self, "preflight_btn", None),
            getattr(self, "test_dial_btn", None),
            getattr(self, "hangup_btn", None),
            getattr(self, "export_btn", None),
        ):
            if widget is not None:
                widget.setEnabled(not running)
        self._set_start_buttons(not running)
        for widget in (
            getattr(self, "pause_btn", None),
            getattr(self, "resume_btn", None),
            getattr(self, "skip_btn", None),
            getattr(self, "stop_btn", None),
        ):
            if widget is not None:
                widget.setEnabled(running)

    def _set_start_buttons(self, enabled: bool) -> None:
        for widget in (
            getattr(self, "single_btn", None),
            getattr(self, "batch_btn", None),
            getattr(self, "preflight_btn", None),
        ):
            if widget is not None:
                widget.setEnabled(bool(enabled))

    def _append_log(self, message: str) -> None:
        self.log_view.appendPlainText(str(message))
        bar = self.log_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def stop(self) -> None:
        """主窗口关闭时调用：优雅停止并等待后台线程退出。"""
        self._settings_timer.stop()
        if self.control is not None:
            self.control.request_stop()
        if self._quality_dialog is not None:
            try:
                self._quality_dialog.reject()
            except RuntimeError:
                pass
            self._quality_dialog = None
        self._resolve_pending()
        self._save_settings()
        settings = self.context.settings
        if settings is not None:
            settings.sync()
        self.runner.wait(15000)
        self._running = False
        self.control = None
        if hasattr(self, "status_label"):
            self._set_running(False)







