"""实时监测与分析页：实时核心参数 / 邻区 / 事件告警 / 趋势曲线 / 问题点位。

English: monitor sampling runs in a worker thread and emits immutable
``LiveSnapshot`` objects. ``snapshot_ready`` is also consumed by MainWindow to
push the latest GNSS into the persistent top bar, so do not reorder or replace
it with direct widget access.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from db.models import POINT_STATUS, label_of
from gui.chart_widget import ChartSeries, LineChart, ReferenceLine
from gui.context import AppContext
from gui.theme import signal_color
from gui.widgets import Card, make_button, set_table_columns, show_error
from gui.workers import TaskRunner
from services.analysis_service import TREND_METRICS
from services.device_service import rsrp_quality
from services.monitor_service import LiveSnapshot


class MetricTile(QFrame):
    """实时参数块（标题 + 大号数值）。"""

    def __init__(self, caption: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setStyleSheet(
            "QFrame { background:#f8fafc; border:1px solid #e5e7eb; border-radius:8px; }"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(0)
        self.caption = QLabel(caption)
        self.caption.setStyleSheet("color:#64748b; font-size:11px; border:none; background:transparent;")
        self.value = QLabel("—")
        self.value.setStyleSheet("color:#0f172a; font-size:18px; font-weight:700; border:none; background:transparent;")
        layout.addWidget(self.caption)
        layout.addWidget(self.value)

    def set_value(self, text: str, color: str | None = None) -> None:
        self.value.setText(text or "—")
        self.value.setStyleSheet(
            f"color:{color}; font-size:18px; font-weight:700; border:none; background:transparent;"
            if color
            else "color:#0f172a; font-size:18px; font-weight:700; border:none; background:transparent;"
        )


class MonitorPage(QWidget):
    """实时监测 + 邻区 + 事件告警 + 趋势/问题点位分析。"""

    notify = pyqtSignal(str)
    project_changed = pyqtSignal(int)
    alert = pyqtSignal(str)
    snapshot_ready = pyqtSignal(object)

    METRICS = (
        ("运营商", "operator"),
        ("PLMN", "plmn"),
        ("MCC", "mcc"),
        ("MNC", "mnc"),
        ("ECI（eNB-小区号）", "eci"),
        ("eNB ID", "enb"),
        ("TAC", "tac"),
        ("网络制式", "mode"),
        ("PCI", "pci"),
        ("EARFCN", "earfcn"),
        ("下行频率", "freq"),
        ("频段 / 双工", "band"),
        ("带宽", "bandwidth"),
        ("TA", "ta"),
        ("RSRP", "rsrp"),
        ("RSRQ", "rsrq"),
        ("SINR", "sinr"),
        ("RSSI", "rssi"),
        ("信号格", "level"),
        ("小区类型", "celltype"),
        ("通话状态", "call"),
        ("驻网状态", "service"),
    )

    LIVE_CHART_METRICS = (
        ("RSRP", "rsrp", "dBm"),
        ("RSRQ", "rsrq", "dB"),
        ("SINR", "sinr", "dB"),
        ("RSSI", "rssi", "dBm"),
        ("PCI", "pci", ""),
        ("TA", "ta", ""),
        ("带宽", "bandwidth", "MHz"),
        ("信号格", "level", ""),
    )
    HISTORY_SIZE = 120

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.runner = TaskRunner()
        self._project_id: int | None = None
        self._floor: str | None = None
        self._point_id: int | None = None
        self._running = False
        self._paused_for_execution = False
        self._paused_for_scan = False
        self._busy = False
        self._last_snapshot: LiveSnapshot | None = None
        self._history: deque[LiveSnapshot] = deque(maxlen=self.HISTORY_SIZE)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self._build_ui()
        self.reload_projects()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("实时监测与信号分析")
        title.setObjectName("sectionTitle")
        subtitle = QLabel("实时服务小区 / 邻区排序与强干扰高亮 / 射频事件告警 / 趋势曲线 / 问题点位一键筛选")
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
        self.project_combo.setMinimumWidth(280)
        self.project_combo.currentIndexChanged.connect(self._on_project_changed)
        header.addWidget(self.project_combo)
        header.addWidget(QLabel("楼层"))
        self.floor_combo = QComboBox()
        self.floor_combo.setMinimumWidth(100)
        self.floor_combo.currentIndexChanged.connect(self._on_floor_changed)
        header.addWidget(self.floor_combo)
        header.addWidget(QLabel("点位"))
        self.point_combo = QComboBox()
        self.point_combo.setMinimumWidth(160)
        self.point_combo.currentIndexChanged.connect(self._on_point_changed)
        header.addWidget(self.point_combo)
        self.reload_btn = make_button("刷新")
        self.reload_btn.clicked.connect(self.reload_projects)
        header.addWidget(self.reload_btn)
        root.addLayout(header)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_live_tab(), "实时监测")
        self.tabs.addTab(self._build_analysis_tab(), "趋势与问题点位")
        root.addWidget(self.tabs, 1)

    def _build_live_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)

        metrics_card = Card("实时服务小区", "每 N 秒读取一次 dumpsys telephony.registry，口径与采集器一致")
        controls = QHBoxLayout()
        controls.setSpacing(8)
        self.live_btn = make_button("开始实时监测", primary=True)
        self.live_btn.clicked.connect(self._toggle_live)
        controls.addWidget(self.live_btn)
        controls.addWidget(QLabel("刷新间隔"))
        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(500, 10000)
        self.interval_spin.setSingleStep(500)
        self.interval_spin.setValue(2000)
        self.interval_spin.setSuffix(" ms")
        controls.addWidget(self.interval_spin)
        self.popup_check = QCheckBox("异常事件横幅提醒")
        self.popup_check.setChecked(True)
        controls.addWidget(self.popup_check)
        controls.addStretch(1)
        self.live_status = QLabel("未开始")
        self.live_status.setObjectName("cardHint")
        # 状态行可能要带「显示的是缓存值」提示：不参与布局宽度计算，完整内容放 tooltip
        self.live_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        controls.addWidget(self.live_status)
        metrics_card.add_layout(controls)

        grid = QGridLayout()
        grid.setSpacing(8)
        self.metric_tiles: dict[str, MetricTile] = {}
        for index, (caption, key) in enumerate(self.METRICS):
            row, column = divmod(index, 5)
            tile = MetricTile(caption)
            tile.setToolTip(caption)
            self.metric_tiles[key] = tile
            grid.addWidget(tile, row, column)
        metrics_card.add_layout(grid)

        lower = QSplitter(Qt.Horizontal)
        lower.setChildrenCollapsible(False)
        lower.addWidget(self._build_neighbor_card())
        lower.addWidget(self._build_event_card())
        lower.addWidget(self._build_gnss_card())
        lower.setSizes([520, 340, 380])

        content = QSplitter(Qt.Vertical)
        content.setChildrenCollapsible(False)
        content.addWidget(metrics_card)
        content.addWidget(self._build_live_chart_card())
        content.addWidget(lower)
        content.setSizes([330, 230, 320])
        layout.addWidget(content, 1)
        return page

    def _build_live_chart_card(self) -> Card:
        card = Card("实时趋势曲线", "随实时监测滚动刷新，只保留最近 120 个采样点；曲线断点表示该次未取到值")
        controls = QHBoxLayout()
        controls.setSpacing(8)
        controls.addWidget(QLabel("指标"))
        self.live_metric_combo = QComboBox()
        for label, key, unit in self.LIVE_CHART_METRICS:
            self.live_metric_combo.addItem(f"{label}（{unit}）" if unit else label, key)
        self.live_metric_combo.currentIndexChanged.connect(self._update_live_chart)
        controls.addWidget(self.live_metric_combo)
        controls.addStretch(1)
        self.live_chart_info = QLabel("开始实时监测后自动绘制")
        self.live_chart_info.setObjectName("cardHint")
        controls.addWidget(self.live_chart_info)
        card.add_layout(controls)
        self.live_chart = LineChart()
        self.live_chart.setMinimumHeight(170)
        card.add(self.live_chart)
        return card

    def _build_neighbor_card(self) -> Card:
        card = Card("邻区列表", "按 RSRP 降序；同频强电平邻区标红")
        self.neighbor_table = QTableWidget(0, 8)
        self.neighbor_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.neighbor_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.neighbor_table.setAlternatingRowColors(True)
        self.neighbor_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.neighbor_table,
            ["PCI", "频点", "频段", "RSRP", "RSRQ", "RSSI", "同频", "强干扰"],
            [70, 90, 70, 90, 80, 80, 60, 80],
        )
        card.add(self.neighbor_table)
        self.neighbor_info = QLabel("—")
        self.neighbor_info.setObjectName("cardHint")
        card.add(self.neighbor_info)
        return card

    def _build_gnss_card(self) -> Card:
        card = Card(
            "卫星定位",
            "辅助 APK 读取最近定位与 GnssStatus；可在手机端「4G探针」开启持续定位（PC 只读）；"
            "室内 / 未开定位时显示未采集",
        )
        self.gnss_coord = QLabel("—")
        self.gnss_coord.setObjectName("resultLabel")
        self.gnss_coord.setWordWrap(True)
        self.gnss_coord.setTextInteractionFlags(Qt.TextSelectableByMouse)
        card.add(self.gnss_coord)

        grid = QGridLayout()
        grid.setSpacing(6)
        self.gnss_tiles: dict[str, MetricTile] = {}
        for index, (key, caption) in enumerate(
            (
                ("altitude", "海拔"),
                ("accuracy", "水平精度"),
                ("satellite", "定位/可见卫星"),
                ("cn0", "平均/最强 CN0"),
            )
        ):
            tile = MetricTile(caption)
            self.gnss_tiles[key] = tile
            row, column = divmod(index, 2)
            grid.addWidget(tile, row, column)
        card.add_layout(grid)

        self.gnss_table = QTableWidget(0, 6)
        self.gnss_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.gnss_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.gnss_table.setAlternatingRowColors(True)
        self.gnss_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.gnss_table,
            ["卫星", "星座", "CN0", "仰角", "方位", "参与定位"],
            [54, 66, 58, 54, 54, 66],
        )
        card.add(self.gnss_table)
        self.gnss_info = QLabel("—")
        self.gnss_info.setObjectName("cardHint")
        self.gnss_info.setWordWrap(True)
        card.add(self.gnss_info)
        return card

    def _build_event_card(self) -> Card:
        card = Card("事件告警", "弱覆盖 / 干扰 / SINR 骤降 / 脱网 / 切换 / 掉话，自动写 t_rf_event")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.event_info = QLabel("—")
        self.event_info.setObjectName("cardHint")
        self.clear_event_btn = make_button("清空显示")
        self.clear_event_btn.clicked.connect(lambda: self.event_table.setRowCount(0))
        row.addWidget(self.event_info, 1)
        row.addWidget(self.clear_event_btn)
        card.add_layout(row)
        self.event_table = QTableWidget(0, 3)
        self.event_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.event_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.event_table.setAlternatingRowColors(True)
        self.event_table.verticalHeader().setVisible(False)
        set_table_columns(self.event_table, ["时间", "类型", "详情"], [80, 100, 240])
        card.add(self.event_table)
        return card

    def _build_analysis_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)

        chart_card = Card("趋势曲线", "按采样时间顺序查询数据库；支持按工程 / 楼层 / 点位筛选")
        controls = QHBoxLayout()
        controls.setSpacing(8)
        controls.addWidget(QLabel("指标"))
        self.metric_combo = QComboBox()
        for key, (label, unit) in TREND_METRICS.items():
            self.metric_combo.addItem(f"{label}（{unit}）", key)
        self.metric_combo.currentIndexChanged.connect(self._refresh_chart)
        controls.addWidget(self.metric_combo)
        self.refresh_chart_btn = make_button("刷新曲线", primary=True)
        self.refresh_chart_btn.clicked.connect(self._refresh_chart)
        controls.addWidget(self.refresh_chart_btn)
        controls.addStretch(1)
        chart_card.add_layout(controls)
        self.chart_summary = QLabel("请选择工程后查看趋势")
        self.chart_summary.setObjectName("cardHint")
        chart_card.add(self.chart_summary)
        self.chart = LineChart()
        chart_card.add(self.chart)

        problem_card = Card("问题点位", "弱覆盖 / 高干扰 / 通话失败 / 测试失败，一键筛选并标红")
        problem_row = QHBoxLayout()
        problem_row.setSpacing(8)
        self.problem_btn = make_button("一键筛选所有问题点位", primary=True)
        self.problem_btn.clicked.connect(self._load_problems)
        self.problem_summary = QLabel("尚未筛选")
        self.problem_summary.setObjectName("cardHint")
        problem_row.addWidget(self.problem_btn)
        problem_row.addWidget(self.problem_summary, 1)
        problem_card.add_layout(problem_row)
        self.problem_table = QTableWidget(0, 8)
        self.problem_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.problem_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.problem_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.problem_table.setAlternatingRowColors(True)
        self.problem_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.problem_table,
            ["问题", "楼层", "点位", "状态", "RSRP（最低）", "SINR", "通话失败", "事件"],
            [150, 64, 160, 78, 130, 70, 80, 60],
        )
        self.problem_table.cellDoubleClicked.connect(self._on_problem_activated)
        problem_card.add(self.problem_table)

        splitter = QSplitter(Qt.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(chart_card)
        splitter.addWidget(problem_card)
        splitter.setSizes([460, 300])
        layout.addWidget(splitter, 1)
        return page

    # ------------------------------------------------------------------
    # 筛选
    # ------------------------------------------------------------------
    def reload_projects(self) -> None:
        previous = self._project_id
        try:
            rows = self.context.project_service.list_projects()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "实时分析", exc)
            return
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        self.project_combo.addItem("请选择工程", None)
        for row in rows:
            self.project_combo.addItem(f"{row['project_no']} · {row['site_name']}", int(row["project_id"]))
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
        self._fill_floors()
        self._reset_monitor()
        self._load_events()
        self._refresh_chart()
        if self._project_id is not None:
            self.project_changed.emit(self._project_id)

    def _fill_floors(self) -> None:
        current = self.floor_combo.currentData()
        floors: list[str] = []
        if self._project_id is not None and self.context.analysis_service is not None:
            try:
                floors = self.context.analysis_service.floor_options(self._project_id)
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
        self._floor = self.floor_combo.currentData()
        self._fill_points()

    def _fill_points(self) -> None:
        current = self.point_combo.currentData()
        rows = []
        if self._project_id is not None:
            try:
                rows = self.context.query_service.point_list(self._project_id, self._floor)
            except Exception:  # noqa: BLE001
                rows = []
        self.point_combo.blockSignals(True)
        self.point_combo.clear()
        self.point_combo.addItem("全部点位", None)
        for row in rows:
            self.point_combo.addItem(
                f"{row['floor']} {row['point_name']}", int(row["point_id"])
            )
        index = self.point_combo.findData(current)
        self.point_combo.setCurrentIndex(index if index >= 0 else 0)
        self.point_combo.blockSignals(False)
        self._point_id = self.point_combo.currentData()

    def _on_floor_changed(self, _index: int = -1) -> None:
        self._floor = self.floor_combo.currentData()
        self._fill_points()
        self._reset_monitor()
        self._load_events()
        self._refresh_chart()

    def _on_point_changed(self, _index: int = -1) -> None:
        self._point_id = self.point_combo.currentData()
        self._reset_monitor()
        self._refresh_chart()

    def _reset_monitor(self) -> None:
        if self.context.monitor_service is not None:
            self.context.monitor_service.reset(self._project_id, self._point_id)
        self._history.clear()
        self.live_chart.clear("筛选条件已切换，等待新的采样")
        self.live_chart_info.setText("—")
        self.gnss_coord.setText("—")
        for tile in self.gnss_tiles.values():
            tile.set_value("—")
        self.gnss_table.setRowCount(0)
        self.gnss_info.setText("—")
        if self._running:
            self.live_status.setText("筛选条件已切换，下个周期生效")

    def _load_events(self) -> None:
        """切工程/楼层时把历史事件从数据库装回事件卡片。"""
        self.event_table.setRowCount(0)
        service = self.context.analysis_service
        if service is None or self._project_id is None:
            self.event_info.setText("—")
            return
        try:
            rows = service.event_timeline(self._project_id, floor=self._floor, limit=200)
        except Exception as exc:  # noqa: BLE001
            self.event_info.setText(f"读取事件失败：{exc}")
            return
        for row in rows:
            label, message = service.describe_event(row)
            position = self.event_table.rowCount()
            self.event_table.insertRow(position)
            values = [str(row["event_time"] or "")[-8:], label, message or label]
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setForeground(QColor("#b91c1c"))
                self.event_table.setItem(position, column, item)
        self.event_info.setText(f"历史事件 {len(rows)} 条（最近在前）")


    # ------------------------------------------------------------------
    # 实时监测
    # ------------------------------------------------------------------
    def _toggle_live(self) -> None:
        if self._running:
            self._stop_live()
        else:
            self._start_live()

    def _start_live(self) -> None:
        if self.context.monitor_service is None:
            show_error(
                self,
                "实时监测",
                self.context.device_error or "设备服务不可用：请先连接手机并确认 adb 可用",
            )
            return
        self._reset_monitor()
        self._running = True
        self._paused_for_execution = False
        self._paused_for_scan = False
        self.live_btn.setText("停止实时监测")
        self.live_btn.setProperty("primary", "false")
        self.live_btn.style().unpolish(self.live_btn)
        self.live_btn.style().polish(self.live_btn)
        self.interval_spin.setEnabled(False)
        self.live_status.setText("采集中…")
        self.live_status.setStyleSheet("")
        self.timer.setInterval(max(500, self.interval_spin.value()))
        self.timer.start()
        self._tick()

    def _stop_live(self) -> None:
        self.timer.stop()
        self._running = False
        self._paused_for_execution = False
        self._paused_for_scan = False
        self.live_btn.setText("开始实时监测")
        self.live_btn.setProperty("primary", "true")
        self.live_btn.style().unpolish(self.live_btn)
        self.live_btn.style().polish(self.live_btn)
        self.interval_spin.setEnabled(True)
        suffix = ""
        if self._last_snapshot is not None:
            suffix = f"（最后采样 {self._last_snapshot.captured_at[-8:]}）"
        self.live_status.setText(f"已停止{suffix}")

    def pause_for_execution(self) -> bool:
        """自动化测试开始时暂停轮询；保持 ``_running``，用户仍可主动停止。"""
        if not self._running or self._paused_for_execution:
            return False
        self._paused_for_execution = True
        self.timer.stop()
        self.live_status.setText("测试执行中，实时监测已暂停（结束后自动恢复）")
        return True

    def resume_after_execution(self) -> bool:
        """测试结束后恢复；用户若已手动停止，则保持停止。"""
        if not self._paused_for_execution or not self._running:
            self._paused_for_execution = False
            return False
        self._paused_for_execution = False
        if self._paused_for_scan:
            return False
        self.timer.setInterval(max(500, self.interval_spin.value()))
        self.timer.start()
        self.live_status.setText("测试已结束，实时监测已恢复")
        self._tick()
        return True

    def pause_for_scan(self) -> bool:
        """扫图采样开始时暂停轮询，避免两个入口同时抢 adb。"""
        if not self._running or self._paused_for_execution or self._paused_for_scan:
            return False
        self._paused_for_scan = True
        self.timer.stop()
        self.live_status.setText("扫图采样中，实时监测已暂停（扫图结束后自动恢复）")
        return True

    def resume_after_scan(self) -> bool:
        """扫图结束后恢复；执行中或用户已手动停止时保持停止。"""
        if not self._paused_for_scan:
            return False
        self._paused_for_scan = False
        if not self._running or self._paused_for_execution:
            return False
        self.timer.setInterval(max(500, self.interval_spin.value()))
        self.timer.start()
        self.live_status.setText("扫图采样已结束，实时监测已恢复")
        self._tick()
        return True

    def _tick(self) -> None:
        if (
            not self._running
            or self._paused_for_execution
            or self._paused_for_scan
            or self._busy
        ):
            return
        service = self.context.monitor_service
        if service is None:
            return
        self._busy = True
        project_id = self._project_id
        point_id = self._point_id
        persist = project_id is not None

        def job() -> Any:
            return service.sample(
                project_id=project_id,
                point_id=point_id,
                persist=persist,
            )

        self.runner.submit(job, self._on_snapshot, self._on_live_error, name="live_monitor")

    def _on_snapshot(self, snapshot: object) -> None:
        self._busy = False
        if not isinstance(snapshot, LiveSnapshot):
            return
        self._last_snapshot = snapshot
        self._history.append(snapshot)
        self._update_metrics(snapshot)
        self._update_live_chart()
        self._update_neighbors(snapshot)
        self._add_events(snapshot)
        self._update_gnss(snapshot)
        self.snapshot_ready.emit(snapshot)

    def _on_live_error(self, exc: object) -> None:
        self._busy = False
        message = str(exc)
        self.live_status.setText(f"采集失败：{message}")
        self.live_status.setStyleSheet("color:#b91c1c;")
        self.notify.emit(f"实时监测失败：{message}")

    def _update_metrics(self, snapshot: LiveSnapshot) -> None:
        rsrp_color = signal_color(rsrp_quality(snapshot.rsrp)[1])
        sinr = snapshot.sinr
        sinr_color = (
            None
            if sinr is None
            else "#16a34a"
            if sinr >= 10
            else "#dc2626"
            if sinr <= 0
            else "#d97706"
        )
        values: dict[str, tuple[str, str | None]] = {
            "operator": (snapshot.operator_label, None),
            "plmn": (snapshot.plmn_text, None),
            "mcc": (snapshot.mcc_text, None),
            "mnc": (snapshot.mnc_text, None),
            "eci": (snapshot.eci_text, None),
            "enb": ("—" if snapshot.enb_id is None else str(snapshot.enb_id), None),
            "tac": ("—" if snapshot.tac is None else str(snapshot.tac), None),
            "mode": (snapshot.network_mode or "—", None),
            "pci": ("—" if snapshot.pci is None else str(snapshot.pci), None),
            "earfcn": ("—" if snapshot.earfcn is None else str(snapshot.earfcn), None),
            "freq": (snapshot.freq_text, None),
            "band": (snapshot.band_text, None),
            "bandwidth": (snapshot.bandwidth_text, None),
            "ta": ("—" if snapshot.ta is None else str(snapshot.ta), None),
            "rsrp": ("—" if snapshot.rsrp is None else f"{snapshot.rsrp:g} dBm", rsrp_color),
            "rsrq": ("—" if snapshot.rsrq is None else f"{snapshot.rsrq:g} dB", None),
            "sinr": ("—" if snapshot.sinr is None else f"{snapshot.sinr:g} dB", sinr_color),
            "rssi": ("—" if snapshot.rssi is None else f"{snapshot.rssi:g} dBm", None),
            "level": ("—" if snapshot.level is None else str(snapshot.level), None),
            "celltype": (snapshot.cell_type_text, None),
            "call": (snapshot.call_label, None),
            "service": (
                snapshot.in_service_text,
                None
                if snapshot.in_service is None
                else "#16a34a"
                if snapshot.in_service
                else "#dc2626",
            ),
        }
        for key, (text, color) in values.items():
            tile = self.metric_tiles.get(key)
            if tile is not None:
                tile.set_value(text, color)
        self.live_status.setStyleSheet("color:#b45309;" if snapshot.identity_note else "")
        text = (
            f"{snapshot.captured_at} · 设备 {snapshot.serial} · {snapshot.operator_label} · "
            f"{snapshot.cell_type_text} {snapshot.band_text} · "
            f"{snapshot.in_service_text} · 邻区 {len(snapshot.neighbors)} 个"
            f"（{snapshot.identity_source_text}） · 卫星 {snapshot.gnss_satellite_text}"
        )
        if snapshot.gnss_source_text:
            text += f" · 定位通道 {snapshot.gnss_source_text}"
        if snapshot.identity_note:
            # APK 断源时用橙字说明「这一帧不是刚刚读到的」，避免被当成实时值
            text += f" · {snapshot.identity_note}"
        self.live_status.setText(text)
        self.live_status.setToolTip(text)

    def _update_live_chart(self, *_args: object) -> None:
        """把最近 N 个采样点画成单指标曲线（None 自动断线）。"""
        key = str(self.live_metric_combo.currentData() or "rsrp")
        label, unit = self._chart_meta(key)
        labels = [item.captured_at[-8:] for item in self._history]
        values = [item.value_of(key) for item in self._history]
        known = [value for value in values if value is not None]
        if not known:
            self.live_chart.clear("开始实时监测后自动绘制该指标曲线")
            self.live_chart_info.setText("—")
            return
        self.live_chart.set_series(
            [ChartSeries(label, values, labels, "#2563eb")],
            title=f"{label} 实时曲线（最近 {len(values)} 个采样点）",
            unit=unit,
            references=self._references(key),
        )
        latest = known[-1]
        self.live_chart_info.setText(
            f"最新 {label} {latest:g}{(' ' + unit) if unit else ''} · "
            f"最高 {max(known):g} / 最低 {min(known):g} · "
            f"有效 {len(known)}/{len(values)} 点"
        )

    def _chart_meta(self, key: str) -> tuple[str, str]:
        for label, name, unit in self.LIVE_CHART_METRICS:
            if name == key:
                return label, unit
        return key, ""

    def _update_neighbors(self, snapshot: LiveSnapshot) -> None:
        neighbors = snapshot.neighbors
        self.neighbor_table.clearSpans()
        self.neighbor_table.setRowCount(len(neighbors) or 1)
        strong = 0
        for row, neighbor in enumerate(neighbors):
            strong += int(neighbor.strong_interference)
            values = [
                "—" if neighbor.pci is None else str(neighbor.pci),
                "—" if neighbor.earfcn is None else str(neighbor.earfcn),
                neighbor.band or "—",
                neighbor.rsrp_text,
                "—" if neighbor.rsrq is None else f"{neighbor.rsrq:g}",
                neighbor.rssi_text,
                "是" if neighbor.same_freq else "否",
                "是" if neighbor.strong_interference else "",
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if neighbor.strong_interference:
                    item.setForeground(QColor("#b91c1c"))
                    item.setBackground(QColor("#fee2e2"))
                self.neighbor_table.setItem(row, column, item)
        if not neighbors:
            # 空列表也要给出一行说明：手机没上报邻区 ≠ 界面没刷新
            source = snapshot.identity_source_text
            if snapshot.apk_captured_at:
                source += f" {snapshot.apk_captured_at[-8:]}"
            reason = snapshot.identity_note or "手机当前只上报服务小区"
            masked = (
                f"；另有 {snapshot.masked_neighbors} 个邻区被系统打码（无 PCI，已隐藏）"
                if snapshot.masked_neighbors
                else ""
            )
            item = QTableWidgetItem(
                f"暂无可用邻区：{reason}{masked}；数据源 {source}，"
                f"本次刷新 {snapshot.captured_at[-8:]}；换位置或主服变化后自动刷新"
            )
            item.setForeground(QColor("#6b7280"))
            self.neighbor_table.setItem(0, 0, item)
            self.neighbor_table.setSpan(0, 0, 1, self.neighbor_table.columnCount())
        source = snapshot.identity_source_text
        if snapshot.apk_captured_at:
            source += f" {snapshot.apk_captured_at[-8:]}"
        info = f"共 {len(neighbors)} 个邻区，强干扰 {strong} 个"
        if snapshot.masked_neighbors:
            info += f"，另有 {snapshot.masked_neighbors} 个被系统打码（无 PCI，已隐藏）"
        info += (
            f"；数据源 {source}；"
            f"主服 PCI {snapshot.pci if snapshot.pci is not None else '—'} / "
            f"{snapshot.band_text} / EARFCN {snapshot.earfcn if snapshot.earfcn is not None else '—'} / "
            f"RSRP {snapshot.metric_text('rsrp')} dBm"
        )
        if snapshot.identity_note:
            info += f"；{snapshot.identity_note}"
        elif snapshot.apk_error:
            info += f"；辅助 APK 未就绪：{snapshot.apk_error}"
        self.neighbor_info.setText(info)
        self.neighbor_info.setToolTip(info)

    def _update_gnss(self, snapshot: LiveSnapshot) -> None:
        """卫星定位卡片：坐标 / 精度 / 卫星列表；无定位时明确标注未采集。"""
        gnss = snapshot.gnss
        self.gnss_coord.setText(snapshot.gnss_coordinate_text)
        self.gnss_coord.setStyleSheet(
            "color:#0f172a;" if snapshot.gnss_fix else "color:#6b7280;"
        )
        self.gnss_tiles["altitude"].set_value(snapshot.gnss_altitude_text)
        self.gnss_tiles["accuracy"].set_value(snapshot.gnss_accuracy_text)
        self.gnss_tiles["satellite"].set_value(snapshot.gnss_satellite_text)
        self.gnss_tiles["cn0"].set_value(
            "—" if gnss is None or gnss.mean_cn0 is None else f"{float(gnss.mean_cn0):g} dBHz"
        )

        satellites = gnss.satellites if gnss is not None else []
        self.gnss_table.clearSpans()
        self.gnss_table.setRowCount(len(satellites) or 1)
        if satellites:
            for row, satellite in enumerate(satellites):
                values = [
                    "—" if satellite.svid is None else str(satellite.svid),
                    satellite.constellation_label,
                    "—" if satellite.cn0 is None else f"{float(satellite.cn0):g}",
                    "—" if satellite.elevation is None else f"{float(satellite.elevation):g}",
                    "—" if satellite.azimuth is None else f"{float(satellite.azimuth):g}",
                    "是" if satellite.used_in_fix else "",
                ]
                for column, text in enumerate(values):
                    item = QTableWidgetItem(text)
                    if satellite.used_in_fix:
                        item.setForeground(QColor("#1d4ed8"))
                    self.gnss_table.setItem(row, column, item)
        else:
            item = QTableWidgetItem(
                f"暂无卫星明细：{snapshot.gnss_status_text}；请确认定位开关已打开、且手机在室外可见天空"
            )
            item.setForeground(QColor("#6b7280"))
            self.gnss_table.setItem(0, 0, item)
            self.gnss_table.setSpan(0, 0, 1, self.gnss_table.columnCount())

        parts = [
            f"定位 {snapshot.gnss_status_text}",
            f"星座 {snapshot.constellation_summary()}",
            f"来源 {snapshot.gnss_provider_text}",
        ]
        if snapshot.gnss_source_text:
            parts.append(f"通道 {snapshot.gnss_source_text}")
        if gnss is not None and gnss.fix_time:
            parts.append(f"定位时间 {gnss.fix_time}")
        if gnss is not None and gnss.age_s is not None:
            parts.append(f"时效 {snapshot.gnss_age_text}")
        if snapshot.apk_captured_at:
            parts.append(f"APK 读取 {snapshot.apk_captured_at[-8:]}")
        info = " · ".join(parts)
        self.gnss_info.setText(info)
        self.gnss_info.setToolTip(info)

    def _add_events(self, snapshot: LiveSnapshot) -> None:
        for event in reversed(snapshot.events):
            self.event_table.insertRow(0)
            values = [event.event_time[-8:], event.label, event.message or event.label]
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setForeground(QColor("#b91c1c"))
                self.event_table.setItem(0, column, item)
        while self.event_table.rowCount() > 200:
            self.event_table.removeRow(self.event_table.rowCount() - 1)
        if snapshot.events:
            if snapshot.project_id is None:
                persist_text = "；未选择工程，事件仅显示不写库"
            elif snapshot.persist_error:
                persist_text = f"；写库失败：{snapshot.persist_error}"
            else:
                persist_text = "；已写入事件表"
            self.event_info.setText(
                f"本次新增 {len(snapshot.events)} 条，当前显示 {self.event_table.rowCount()} 条"
                + persist_text
            )
            self.notify.emit(
                "射频事件：" + "；".join(f"[{item.label}] {item.message}" for item in snapshot.events)
            )
            if self.popup_check.isChecked():
                self._show_alert(snapshot)
        else:
            self.event_info.setText(f"当前显示 {self.event_table.rowCount()} 条")

    def _show_alert(self, snapshot: LiveSnapshot) -> None:
        """非模态顶部横幅：不抢焦点、不阻塞实时刷新。"""
        text = "；".join(item.line() for item in snapshot.events)
        if snapshot.persist_error:
            text += f"；注意：事件写库失败（{snapshot.persist_error}）"
        self.alert.emit("射频异常：" + text)

    # ------------------------------------------------------------------
    # 趋势与问题点位
    # ------------------------------------------------------------------
    def _refresh_chart(self, *_args: object) -> None:
        service = self.context.analysis_service
        if service is None or self._project_id is None:
            self.chart.clear("请选择工程")
            self.chart_summary.setText("请选择工程后查看趋势")
            return
        metric = str(self.metric_combo.currentData() or "rsrp")
        try:
            series = service.trend(
                self._project_id,
                metric=metric,
                floor=self._floor,
                point_id=self._point_id,
            )
        except Exception as exc:  # noqa: BLE001
            self.chart.clear(f"查询失败：{exc}")
            self.chart_summary.setText(f"查询失败：{exc}")
            return
        if not series.samples:
            self.chart.clear("当前筛选条件没有采样数据")
            self.chart_summary.setText("当前筛选条件没有采样数据（请先执行点位测试）")
            return
        colors = {"rsrp": "#2563eb", "sinr": "#16a34a", "tx_power": "#d97706", "rsrq": "#7c3aed"}
        title_parts = [self._floor or "全部楼层"]
        if self._point_id is not None:
            title_parts.append(self.point_combo.currentText())
        title = f"{' · '.join(title_parts)} · {series.label} 趋势"
        self.chart.set_series(
            [
                ChartSeries(
                    series.label,
                    list(series.values),
                    list(series.labels),
                    colors.get(metric, "#2563eb"),
                )
            ],
            title=title,
            unit=series.unit,
            references=self._references(metric),
        )
        self.chart_summary.setText(series.summary())

    @staticmethod
    def _references(metric: str) -> list[ReferenceLine]:
        if metric == "rsrp":
            return [
                ReferenceLine(-105.0, "弱覆盖门限 -105dBm"),
                ReferenceLine(-95.0, "良好门限 -95dBm", "#d97706"),
            ]
        if metric == "sinr":
            return [ReferenceLine(0.0, "高干扰门限 0dB")]
        if metric == "rsrq":
            return [ReferenceLine(-10.0, "质量门限 -10dB")]
        return []

    def _load_problems(self) -> None:
        service = self.context.analysis_service
        if service is None or self._project_id is None:
            show_error(self, "问题点位", "请先选择工程")
            return
        try:
            points = service.problem_points(self._project_id, floor=self._floor)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "问题点位", exc)
            return
        self.problem_table.setRowCount(len(points))
        weak = interference = call_fail = failed = 0
        for row, point in enumerate(points):
            weak += int("弱覆盖" in point.issues)
            interference += int("高干扰" in point.issues)
            call_fail += int("通话失败" in point.issues)
            failed += int("测试失败" in point.issues)
            values = point.as_row()
            values[3] = label_of(POINT_STATUS, point.test_status, point.test_status)
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if column in (0, 4):
                    item.setForeground(QColor("#b91c1c"))
                if column == 5 and point.sinr_avg is not None and point.sinr_avg <= 0:
                    item.setForeground(QColor("#b91c1c"))
                if column == 6 and point.call_fail_cnt > 0:
                    item.setForeground(QColor("#b91c1c"))
                if column == 7 and point.event_cnt > 0:
                    item.setForeground(QColor("#b91c1c"))
                item.setBackground(QColor("#fef2f2" if point.severity >= 3 else "#fff7ed"))
                if column == 2:
                    item.setData(Qt.UserRole, point.point_id)
                self.problem_table.setItem(row, column, item)
        if points:
            self.problem_summary.setText(
                f"问题点位 {len(points)} 个：弱覆盖 {weak} / 高干扰 {interference} / "
                f"通话失败 {call_fail} / 测试失败 {failed}（双击行可查看该点位趋势）"
            )
        else:
            self.problem_summary.setText("未发现问题点位（弱覆盖 / 高干扰 / 通话失败 / 测试失败）")

    def _on_problem_activated(self, row: int, _column: int) -> None:
        item = self.problem_table.item(row, 2)
        if item is None:
            return
        value = item.data(Qt.UserRole)
        if value is None:
            return
        index = self.point_combo.findData(int(value))
        if index >= 0:
            self.point_combo.setCurrentIndex(index)
            self.tabs.setCurrentIndex(1)

    # ------------------------------------------------------------------
    def stop(self) -> None:
        self._stop_live()
        self.runner.wait(15000)








