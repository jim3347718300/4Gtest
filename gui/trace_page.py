"""测试轨迹页：会话生命周期、逐样本采集、轨迹列表与回放。

页面只通过 ``TraceCollectionService`` / ``QueryService`` 读写数据，
回放画布是纯展示控件，不依赖数据库。

English: trace collection can run for minutes. Start/pause/stop must go through
the service state machine; never mutate the session row from this page.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from PyQt5.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QPainter, QPen
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QSlider,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from db.models import (
    POINT_STATUS,
    SESSION_STATUS,
    SESSION_TRANSPORT,
    label_of,
)
from gui.context import AppContext
from gui.widgets import (
    Card,
    confirm,
    format_coord,
    make_button,
    set_table_columns,
    show_error,
)
from gui.workers import TaskRunner
from services.trace_service import TraceCollectionService

_PAGE_LIMIT = 5000


def _num(value: Any, unit: str = "") -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, float):
        return f"{value:g}{unit}"
    return f"{value}{unit}"


def _json_count(text: Any) -> int:
    if not text:
        return 0
    try:
        value = json.loads(str(text))
    except (TypeError, ValueError, json.JSONDecodeError):
        return 0
    return len(value) if isinstance(value, list) else 0


class TraceReplayCanvas(QWidget):
    """轨迹回放画布：左侧坐标路径，右侧 RSRP 趋势。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(220)
        self._points: list[dict[str, Any]] = []
        self.current_index = 0

    # ------------------------------------------------------------------
    # 数据
    # ------------------------------------------------------------------
    def set_rows(self, rows: list[Any]) -> None:
        points: list[dict[str, Any]] = []
        for row in rows:
            points.append(
                {
                    "time": str(row["sample_time"] or ""),
                    "rsrp": None if row["rsrp"] is None else float(row["rsrp"]),
                    "lat": None if row["latitude"] is None else float(row["latitude"]),
                    "lon": None if row["longitude"] is None else float(row["longitude"]),
                    "pci": row["pci"],
                }
            )
        self._points = points
        self.current_index = 0
        self.update()

    @property
    def point_count(self) -> int:
        return len(self._points)

    def set_current(self, index: int) -> None:
        if not self._points:
            self.current_index = 0
        else:
            self.current_index = max(0, min(int(index), len(self._points) - 1))
        self.update()

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        if not self._points:
            painter.setPen(QColor("#94a3b8"))
            painter.setFont(QFont("Microsoft YaHei UI", 11))
            painter.drawText(
                self.rect(),
                Qt.AlignCenter,
                "选择会话后在这里回放轨迹\n左侧坐标路径 · 右侧 RSRP 趋势",
            )
            return
        outer = QRectF(self.rect()).adjusted(10, 8, -10, -10)
        gap = 18.0
        left_width = max(240.0, outer.width() * 0.56)
        left = QRectF(outer.left(), outer.top(), left_width, outer.height())
        right = QRectF(
            left.right() + gap,
            outer.top(),
            max(160.0, outer.right() - left.right() - gap),
            outer.height(),
        )
        self._draw_path(painter, left)
        self._draw_trend(painter, right)
    def _draw_path(self, painter: QPainter, area: QRectF) -> None:
        painter.setPen(QColor("#334155"))
        painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Bold))
        painter.drawText(area.adjusted(2, 0, 0, 0), Qt.AlignLeft | Qt.AlignTop, "坐标路径")
        plot = area.adjusted(0, 22, 0, 0)
        valid = [
            (index, point["lat"], point["lon"])
            for index, point in enumerate(self._points)
            if point["lat"] is not None and point["lon"] is not None
        ]
        if not valid:
            painter.setPen(QColor("#9ca3af"))
            painter.setFont(QFont("Microsoft YaHei UI", 10))
            painter.drawText(
                plot,
                Qt.AlignCenter,
                "该会话没有定位坐标\n（室内 / 未开定位 / 旧版 APK）",
            )
            return
        lats = [item[1] for item in valid]
        lons = [item[2] for item in valid]
        lat_span = max(max(lats) - min(lats), 1e-9)
        lon_span = max(max(lons) - min(lons), 1e-9)
        pad = 14.0
        inner = plot.adjusted(pad, pad, -pad, -pad)
        positions: dict[int, QPointF] = {}
        for index, lat, lon in valid:
            x = inner.left() + (lon - min(lons)) / lon_span * inner.width()
            y = inner.bottom() - (lat - min(lats)) / lat_span * inner.height()
            positions[index] = QPointF(x, y)
        ordered = [positions[index] for index, _, _ in valid]
        painter.setPen(QPen(QColor("#2563eb"), 2.0))
        for start, end in zip(ordered, ordered[1:]):
            painter.drawLine(start, end)
        if ordered:
            painter.setBrush(QColor("#16a34a"))
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(ordered[0], 4.0, 4.0)
            painter.setBrush(QColor("#dc2626"))
            painter.drawEllipse(ordered[-1], 4.0, 4.0)
        current = positions.get(self.current_index)
        if current is not None:
            painter.setBrush(QColor("#f59e0b"))
            painter.setPen(QPen(QColor("#ffffff"), 2.0))
            painter.drawEllipse(current, 6.5, 6.5)
        painter.setPen(QColor("#64748b"))
        painter.setFont(QFont("Microsoft YaHei UI", 8))
        painter.drawText(
            plot.adjusted(4, 0, -4, -2),
            Qt.AlignLeft | Qt.AlignBottom,
            f"定位点 {len(valid)}/{len(self._points)} · 纬向跨度 {lat_span:.6f}°",
        )

    def _draw_trend(self, painter: QPainter, area: QRectF) -> None:
        painter.setPen(QColor("#334155"))
        painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Bold))
        painter.drawText(area.adjusted(2, 0, 0, 0), Qt.AlignLeft | Qt.AlignTop, "RSRP 趋势")
        plot = area.adjusted(0, 22, 0, 18)
        valid = [
            (index, point["rsrp"])
            for index, point in enumerate(self._points)
            if point["rsrp"] is not None
        ]
        if not valid:
            painter.setPen(QColor("#9ca3af"))
            painter.setFont(QFont("Microsoft YaHei UI", 10))
            painter.drawText(plot, Qt.AlignCenter, "该会话没有 RSRP 数据")
            return
        low = min(value for _, value in valid)
        high = max(value for _, value in valid)
        if high - low < 1.0:
            high += 0.5
            low -= 0.5
        total = max(1, len(self._points) - 1)
        painter.setPen(QPen(QColor("#e5e7eb"), 1.0, Qt.DashLine))
        for ratio in (0.0, 0.5, 1.0):
            y = plot.bottom() - ratio * plot.height()
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor("#94a3b8"))
            painter.setFont(QFont("Microsoft YaHei UI", 8))
            painter.drawText(
                QRectF(plot.left(), y - 9, 50, 18),
                Qt.AlignLeft | Qt.AlignVCenter,
                f"{low + ratio * (high - low):.0f}",
            )
            painter.setPen(QPen(QColor("#e5e7eb"), 1.0, Qt.DashLine))
        points: dict[int, QPointF] = {}
        for index, value in valid:
            x = plot.left() + (index / total) * plot.width()
            y = plot.bottom() - (value - low) / (high - low) * plot.height()
            points[index] = QPointF(x, y)
        ordered = [points[index] for index, _ in valid]
        painter.setPen(QPen(QColor("#0f766e"), 2.0))
        for start, end in zip(ordered, ordered[1:]):
            painter.drawLine(start, end)
        current = points.get(self.current_index)
        if current is not None:
            painter.setBrush(QColor("#f59e0b"))
            painter.setPen(QPen(QColor("#ffffff"), 2.0))
            painter.drawEllipse(current, 5.5, 5.5)
        painter.setPen(QColor("#64748b"))
        painter.setFont(QFont("Microsoft YaHei UI", 8))
        painter.drawText(
            plot.adjusted(4, 0, -4, 0),
            Qt.AlignLeft | Qt.AlignBottom,
            f"最低 {low:.0f} / 最高 {high:.0f} dBm",
        )

class TracePage(QWidget):
    """测试会话 / 逐样本轨迹列表 / 回放（所有读写经由服务层）。"""

    notify = pyqtSignal(str)
    project_changed = pyqtSignal(int)
    progress_received = pyqtSignal(object)

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.trace_service: TraceCollectionService | None = context.trace_service
        self.runner = TaskRunner()
        self._project_id: int | None = None
        self._session_id: int | None = None
        self._rows: list[Any] = []
        self._busy = False
        self._stop_event = threading.Event()
        self._syncing_selection = False
        self._preferred_project_id: int | None = None
        self._play_timer = QTimer(self)
        self._play_timer.setInterval(600)
        self._play_timer.timeout.connect(self._advance_playback)
        self._build_ui()
        self.progress_received.connect(self._on_collect_progress)
        self.reload_projects()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("测试轨迹与回放")
        title.setObjectName("sectionTitle")
        subtitle = QLabel(
            "按会话留存逐样本轨迹（射频 / PCI / GNSS / 邻区 / 事件），可回放坐标路径与 RSRP 趋势"
        )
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
        self.project_combo.setMinimumWidth(300)
        self.project_combo.currentIndexChanged.connect(self._on_project_changed)
        header.addWidget(self.project_combo)
        self.refresh_btn = make_button("刷新", primary=True)
        self.refresh_btn.clicked.connect(self.refresh)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        root.addWidget(self._build_session_card())

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_trace_card())
        self.splitter.addWidget(self._build_replay_card())
        self.splitter.setSizes([720, 500])
        settings = self.context.settings
        sizes = settings.splitter_sizes("trace") if settings is not None else []
        if len(sizes) == 2:
            self.splitter.setSizes(sizes)
        self.splitter.splitterMoved.connect(self._save_splitter)
        root.addWidget(self.splitter, 1)
        self._update_controls()

    def _build_session_card(self) -> Card:
        card = Card(
            "测试会话",
            "一次连续测试 = 一个会话；同一工程最多一个进行中的会话，轨迹逐样本追加",
        )
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("会话"))
        self.session_combo = QComboBox()
        self.session_combo.setMinimumWidth(360)
        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        row.addWidget(self.session_combo, 1)
        self.session_name_edit = QLineEdit()
        self.session_name_edit.setPlaceholderText("新会话名称（可空）")
        self.session_name_edit.setMinimumWidth(160)
        row.addWidget(self.session_name_edit)
        self.new_session_btn = make_button("新建会话", primary=True)
        self.new_session_btn.clicked.connect(self._new_session)
        self.pause_btn = make_button("暂停")
        self.pause_btn.clicked.connect(lambda: self._session_action("pause"))
        self.resume_btn = make_button("继续")
        self.resume_btn.clicked.connect(lambda: self._session_action("resume"))
        self.finish_btn = make_button("结束", danger=True)
        self.finish_btn.clicked.connect(lambda: self._session_action("finish"))
        for widget in (
            self.new_session_btn,
            self.pause_btn,
            self.resume_btn,
            self.finish_btn,
        ):
            row.addWidget(widget)
        card.add_layout(row)

        collect_row = QHBoxLayout()
        collect_row.setSpacing(8)
        collect_row.addWidget(QLabel("采集点位"))
        self.point_combo = QComboBox()
        self.point_combo.setMinimumWidth(260)
        collect_row.addWidget(self.point_combo, 1)
        collect_row.addWidget(QLabel("采样"))
        self.count_spin = QSpinBox()
        self.count_spin.setRange(1, 100)
        self.count_spin.setSuffix(" 次")
        self.count_spin.setValue(int(self.context.config.sample_count))
        collect_row.addWidget(self.count_spin)
        collect_row.addWidget(QLabel("间隔"))
        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(100, 10000)
        self.interval_spin.setSingleStep(100)
        self.interval_spin.setSuffix(" ms")
        self.interval_spin.setValue(int(self.context.config.interval_ms))
        collect_row.addWidget(self.interval_spin)
        self.collect_btn = make_button("开始采集轨迹", primary=True)
        self.collect_btn.clicked.connect(self._start_collect)
        self.stop_btn = make_button("停止", danger=True)
        self.stop_btn.clicked.connect(self._stop_collect)
        collect_row.addWidget(self.collect_btn)
        collect_row.addWidget(self.stop_btn)
        card.add_layout(collect_row)

        self.session_info = QLabel("请选择工程")
        self.session_info.setObjectName("cardHint")
        self.session_info.setWordWrap(True)
        card.add(self.session_info)
        self.progress_label = QLabel("采集进度：—")
        self.progress_label.setObjectName("cardHint")
        self.progress_label.setWordWrap(True)
        card.add(self.progress_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        card.add(self.progress_bar)
        return card

    def _build_trace_card(self) -> Card:
        card = Card("轨迹列表", "按采样时间排序；选中一行即可在右侧回放到该样本")
        self.trace_table = QTableWidget(0, 12)
        self.trace_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.trace_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.trace_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.trace_table.setAlternatingRowColors(True)
        self.trace_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.trace_table,
            [
                "采样时间",
                "楼层 / 点位",
                "来源",
                "RSRP",
                "RSRQ",
                "SINR",
                "PCI",
                "EARFCN",
                "频段",
                "经纬度",
                "邻区",
                "事件",
            ],
            [150, 150, 76, 66, 62, 62, 54, 74, 56, 178, 50, 50],
        )
        self.trace_table.itemSelectionChanged.connect(self._on_trace_selected)
        card.add(self.trace_table)
        self.trace_info = QLabel("—")
        self.trace_info.setObjectName("cardHint")
        self.trace_info.setWordWrap(True)
        card.add(self.trace_info)
        return card

    def _build_replay_card(self) -> Card:
        card = Card("轨迹回放", "滑块 / 播放按钮逐样本回放；坐标路径与 RSRP 趋势同步高亮")
        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.play_btn = make_button("播放")
        self.play_btn.clicked.connect(self._toggle_playback)
        self.prev_btn = make_button("上一条")
        self.prev_btn.clicked.connect(lambda: self._step_playback(-1))
        self.next_btn = make_button("下一条")
        self.next_btn.clicked.connect(lambda: self._step_playback(1))
        controls.addWidget(self.play_btn)
        controls.addWidget(self.prev_btn)
        controls.addWidget(self.next_btn)
        controls.addStretch(1)
        self.replay_position = QLabel("—")
        self.replay_position.setObjectName("cardHint")
        controls.addWidget(self.replay_position)
        card.add_layout(controls)

        self.playback_slider = QSlider(Qt.Horizontal)
        self.playback_slider.setRange(0, 0)
        self.playback_slider.valueChanged.connect(self._on_playback_value)
        card.add(self.playback_slider)

        self.playback_canvas = TraceReplayCanvas()
        card.add(self.playback_canvas)
        self.replay_detail = QLabel("选择会话后开始回放")
        self.replay_detail.setObjectName("cardHint")
        self.replay_detail.setWordWrap(True)
        self.replay_detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        card.add(self.replay_detail)
        return card

    def _save_splitter(self, *_args: object) -> None:
        settings = self.context.settings
        if settings is not None:
            settings.save_splitter("trace", self.splitter.sizes())

    # ------------------------------------------------------------------
    # 工程 / 会话
    # ------------------------------------------------------------------
    def reload_projects(self) -> None:
        previous = self._project_id or self._preferred_project_id
        self._preferred_project_id = None
        try:
            rows = self.context.project_service.list_projects()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "测试轨迹", exc)
            return
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        self.project_combo.addItem("请选择工程", None)
        for row in rows:
            label = f"{row['project_no']} · {row['site_name']}"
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
        self._session_id = None
        self._fill_points()
        self._fill_sessions()
        if self._project_id is not None:
            self.project_changed.emit(self._project_id)

    def _fill_points(self) -> None:
        current = self.point_combo.currentData() if hasattr(self, "point_combo") else None
        self.point_combo.blockSignals(True)
        self.point_combo.clear()
        if self._project_id is not None:
            try:
                rows = self.context.query_service.point_list(self._project_id, None)
            except Exception:  # noqa: BLE001 - 点位列表失败不阻断会话管理
                rows = []
            for row in rows:
                status = label_of(
                    POINT_STATUS,
                    row["test_status"],
                    str(row["test_status"] or ""),
                )
                self.point_combo.addItem(
                    f"{row['floor'] or '—'} · {row['point_name'] or '—'}（{status}）",
                    int(row["point_id"]),
                )
        index = self.point_combo.findData(current) if current is not None else -1
        self.point_combo.setCurrentIndex(index if index >= 0 else 0)
        self.point_combo.blockSignals(False)

    def _fill_sessions(self, select: int | None = None) -> None:
        previous = select if select is not None else self._session_id
        self.session_combo.blockSignals(True)
        self.session_combo.clear()
        if self._project_id is not None and self.trace_service is not None:
            try:
                rows = self.trace_service.session_summaries(self._project_id)
            except Exception:  # noqa: BLE001 - 会话列表失败只影响选择器
                rows = []
            for row in rows:
                session_id = int(row["session_id"])
                status = label_of(
                    SESSION_STATUS,
                    row["status"],
                    str(row["status"] or ""),
                )
                transport = label_of(
                    SESSION_TRANSPORT,
                    row["transport"],
                    str(row["transport"] or ""),
                )
                count = int(row["trace_count"] or row["sample_count"] or 0)
                self.session_combo.addItem(
                    f"#{session_id} {row['session_name'] or '未命名'} · {status}"
                    f" · {count} 条 · {transport}",
                    session_id,
                )
        index = self.session_combo.findData(previous) if previous is not None else -1
        if index < 0 and self.session_combo.count():
            index = 0
        self.session_combo.setCurrentIndex(index if index >= 0 else -1)
        self.session_combo.blockSignals(False)
        self._on_session_changed()

    def _on_session_changed(self, _index: int = -1) -> None:
        data = self.session_combo.currentData()
        self._session_id = int(data) if data is not None else None
        if not self._busy:
            self.progress_label.setText("采集进度：—")
            self.progress_bar.setValue(0)
        self._load_session()

    def _selected_session(self) -> Any | None:
        if self._session_id is None or self.trace_service is None:
            return None
        try:
            return self.trace_service.get_session(self._session_id)
        except Exception:  # noqa: BLE001 - 选择器刷新期间允许暂时读不到
            return None

    def _load_session(self) -> None:
        if self._session_id is None or self.trace_service is None:
            self._rows = []
            self.trace_table.setRowCount(0)
            self.trace_info.setText("请选择工程与会话")
            self.session_info.setText("请选择工程")
            self.playback_canvas.set_rows([])
            self._update_playback()
            self._update_controls()
            return
        try:
            summary = self.trace_service.session_summary(self._session_id)
            self._rows = list(
                self.trace_service.list_traces(self._session_id, limit=_PAGE_LIMIT)
            )
        except Exception as exc:  # noqa: BLE001
            show_error(self, "读取轨迹", exc)
            return
        self._fill_trace_table()
        self._fill_session_info(summary)
        self.playback_slider.blockSignals(True)
        self.playback_slider.setRange(0, max(0, len(self._rows) - 1))
        self.playback_slider.setValue(0)
        self.playback_slider.blockSignals(False)
        self.playback_canvas.set_rows(self._rows)
        self._update_playback()
        self._update_controls()

    def _fill_trace_table(self) -> None:
        self.trace_table.blockSignals(True)
        self.trace_table.setRowCount(len(self._rows))
        for index, row in enumerate(self._rows):
            values = [
                row["sample_time"],
                self._point_label(row["point_id"]),
                label_of(
                    SESSION_TRANSPORT,
                    row["source"],
                    str(row["source"] or ""),
                ),
                _num(row["rsrp"]),
                _num(row["rsrq"]),
                _num(row["sinr"]),
                _num(row["pci"]),
                _num(row["earfcn"]),
                _num(row["band"]),
                format_coord(row["latitude"], row["longitude"]),
                str(_json_count(row["neighbors_json"])),
                str(_json_count(row["events_json"])),
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                if column == 3 and row["rsrp"] is not None:
                    value = float(row["rsrp"])
                    item.setForeground(
                        QColor(
                            "#16a34a"
                            if value >= -95
                            else "#d97706"
                            if value >= -105
                            else "#dc2626"
                        )
                    )
                if column == 10 and _json_count(row["neighbors_json"]):
                    item.setForeground(QColor("#0f766e"))
                if column == 11 and _json_count(row["events_json"]):
                    item.setForeground(QColor("#b45309"))
                self.trace_table.setItem(index, column, item)
        self.trace_table.blockSignals(False)
        self.trace_table.clearSelection()

    def _point_label(self, point_id: Any) -> str:
        if point_id is None:
            return "（点位已删除）"
        index = self.point_combo.findData(int(point_id))
        if index >= 0:
            return self.point_combo.itemText(index)
        return f"点位 #{int(point_id)}"

    def _fill_session_info(self, summary: Any) -> None:
        session = self._selected_session()
        if summary is None and session is None:
            self.session_info.setText("请选择会话")
            return
        data = summary if summary is not None else session
        status = label_of(SESSION_STATUS, data["status"], str(data["status"] or ""))
        transport = label_of(
            SESSION_TRANSPORT,
            data["transport"],
            str(data["transport"] or ""),
        )
        start = data["start_time"] or "—"
        end = data["end_time"] or "进行中"
        keys = data.keys()
        trace_count = int(
            (data["trace_count"] if "trace_count" in keys else 0)
            or data["sample_count"]
            or 0
        )
        point_count = int(data["point_count"] or 0) if "point_count" in keys else 0
        rsrp_avg = data["rsrp_avg"] if "rsrp_avg" in data.keys() else None
        sinr_avg = data["sinr_avg"] if "sinr_avg" in data.keys() else None
        self.session_info.setText(
            f"{data['session_name'] or '未命名'} · {status} · {transport}"
            f"    {start} ~ {end}\n"
            f"轨迹 {trace_count} 条 / 点位 {point_count} 个 · "
            f"RSRP 均值 {_num(rsrp_avg, ' dBm')} / SINR 均值 {_num(sinr_avg, ' dB')}"
        )
        self.trace_info.setText(
            f"当前会话 {trace_count} 条轨迹，列表最多显示最近 {_PAGE_LIMIT} 条；"
            "选中一行可回放到该样本"
        )

    # ------------------------------------------------------------------
    # 回放
    # ------------------------------------------------------------------
    def _on_trace_selected(self) -> None:
        row = self.trace_table.currentRow()
        if row < 0 or not self._rows:
            return
        if getattr(self, "_syncing_selection", False):
            return
        self._syncing_selection = True
        try:
            self.playback_slider.setValue(row)
        finally:
            self._syncing_selection = False

    def _on_playback_value(self, value: int) -> None:
        if not self._rows:
            self.playback_canvas.set_current(0)
            self.replay_position.setText("—")
            self.replay_detail.setText("选择会话后开始回放")
            return
        index = max(0, min(int(value), len(self._rows) - 1))
        self.playback_canvas.set_current(index)
        if not getattr(self, "_syncing_selection", False):
            self._syncing_selection = True
            try:
                self.trace_table.blockSignals(True)
                self.trace_table.selectRow(index)
                self.trace_table.blockSignals(False)
            finally:
                self._syncing_selection = False
        row = self._rows[index]
        self.replay_position.setText(f"第 {index + 1}/{len(self._rows)} 条")
        self.replay_detail.setText(
            f"{row['sample_time']} · {self._point_label(row['point_id'])}\n"
            f"RSRP {_num(row['rsrp'], ' dBm')} · RSRQ {_num(row['rsrq'], ' dB')} · "
            f"SINR {_num(row['sinr'], ' dB')} · PCI {_num(row['pci'])} · "
            f"EARFCN {_num(row['earfcn'])} · {row['band'] or '—'}\n"
            f"坐标 {format_coord(row['latitude'], row['longitude'])} · "
            f"邻区 {_json_count(row['neighbors_json'])} 条 · "
            f"事件 {_json_count(row['events_json'])} 条"
        )

    def _update_playback(self) -> None:
        count = len(self._rows)
        self.prev_btn.setEnabled(count > 0)
        self.next_btn.setEnabled(count > 0)
        self.play_btn.setEnabled(count > 0)
        self.playback_slider.setEnabled(count > 0)
        if count:
            self.playback_slider.setRange(0, count - 1)
            self._on_playback_value(self.playback_slider.value())
        else:
            self.playback_canvas.set_rows([])
            self.replay_position.setText("—")
            self.replay_detail.setText("选择会话后开始回放")
            self._stop_playback()

    def _step_playback(self, delta: int) -> None:
        if not self._rows:
            return
        target = self.playback_slider.value() + int(delta)
        target = max(0, min(target, len(self._rows) - 1))
        self.playback_slider.setValue(target)
        if target in (0, len(self._rows) - 1):
            self._stop_playback()

    def _toggle_playback(self) -> None:
        if self._play_timer.isActive():
            self._stop_playback()
            return
        if not self._rows:
            return
        if self.playback_slider.value() >= len(self._rows) - 1:
            self.playback_slider.setValue(0)
        self._play_timer.start()
        self.play_btn.setText("暂停")

    def _advance_playback(self) -> None:
        if not self._rows:
            self._stop_playback()
            return
        current = self.playback_slider.value()
        if current >= len(self._rows) - 1:
            self._stop_playback()
            return
        self.playback_slider.setValue(current + 1)

    def _stop_playback(self) -> None:
        self._play_timer.stop()
        self.play_btn.setText("播放")

    # ------------------------------------------------------------------
    # 会话操作
    # ------------------------------------------------------------------
    def _new_session(self) -> None:
        if self._project_id is None or self.trace_service is None:
            show_error(self, "新建会话", "请先选择工程")
            return
        try:
            session_id = self.trace_service.start_session(
                self._project_id,
                self.session_name_edit.text(),
            )
        except Exception as exc:  # noqa: BLE001 - 业务校验信息直接给现场
            show_error(self, "新建会话", exc)
            return
        self.session_name_edit.clear()
        self._fill_sessions(select=session_id)
        self.notify.emit(f"已新建测试会话 #{session_id}")

    def _session_action(self, action: str) -> None:
        session = self._selected_session()
        if session is None or self.trace_service is None:
            show_error(self, "测试会话", "请先选择一个会话")
            return
        session_id = int(session["session_id"])
        if action == "finish" and not confirm(
            self,
            "结束会话",
            f"结束会话 #{session_id}（{session['session_name'] or '未命名'}）？\n"
            "结束后不能再向该会话写轨迹。",
        ):
            return
        try:
            if action == "pause":
                self.trace_service.pause_session(session_id)
                message = "会话已暂停"
            elif action == "resume":
                self.trace_service.resume_session(session_id)
                message = "会话已继续"
            elif action == "finish":
                self.trace_service.finish_session(session_id)
                message = "会话已结束"
            else:
                return
        except Exception as exc:  # noqa: BLE001
            show_error(self, "测试会话", exc)
            return
        self._fill_sessions(select=session_id)
        self.notify.emit(message)

    # ------------------------------------------------------------------
    # 轨迹采集
    # ------------------------------------------------------------------
    def _start_collect(self) -> None:
        if self._busy:
            return
        if self.trace_service is None:
            show_error(self, "采集轨迹", "轨迹服务不可用")
            return
        session = self._selected_session()
        if session is None:
            show_error(self, "采集轨迹", "请先选择会话")
            return
        if str(session["status"]) != "running":
            show_error(self, "采集轨迹", "会话不在进行中，请先继续会话")
            return
        point_id = self.point_combo.currentData()
        if point_id is None:
            show_error(self, "采集轨迹", "请先在「采样点配置」创建点位")
            return
        if self.trace_service.collect_service is None:
            show_error(self, "采集轨迹", "采集服务不可用（adb 未连接）")
            return
        session_id = int(session["session_id"])
        count = int(self.count_spin.value())
        interval_ms = int(self.interval_spin.value())
        self._stop_event = threading.Event()
        self._set_busy(True)
        self.progress_label.setText("采集进度：正在启动…")
        self.progress_bar.setValue(0)

        def task() -> Any:
            assert self.trace_service is not None
            return self.trace_service.collect_point(
                session_id,
                int(point_id),
                count=count,
                interval_ms=interval_ms,
                on_progress=lambda progress: self.progress_received.emit(progress),
                stop_event=self._stop_event,
            )

        self.runner.submit(
            task,
            self._on_collect_done,
            self._on_collect_error,
            name="trace-collect",
        )

    def _stop_collect(self) -> None:
        if not self._busy:
            return
        self._stop_event.set()
        self.stop_btn.setEnabled(False)
        self.progress_label.setText("采集进度：正在停止（保留已落库轨迹）…")

    def _on_collect_progress(self, progress: Any) -> None:
        line = getattr(progress, "line", None)
        text = line() if callable(line) else str(progress)
        self.progress_label.setText(f"采集进度：{text}")
        total = int(getattr(progress, "total", 0) or 0)
        index = int(getattr(progress, "index", 0) or 0)
        if total > 0:
            self.progress_bar.setValue(max(0, min(100, int(index * 100 / total))))

    def _on_collect_done(self, outcome: Any) -> None:
        session_id = self._session_id
        self._set_busy(False)
        if session_id is not None:
            self._fill_sessions(select=session_id)
        self._fill_points()
        self.progress_bar.setValue(100)
        summary = getattr(outcome, "summary", None)
        text = summary() if callable(summary) else "轨迹采集完成"
        self.progress_label.setText("采集完成：" + text.replace("\n", " | "))
        self.notify.emit("轨迹采集完成")

    def _on_collect_error(self, exc: BaseException) -> None:
        self._set_busy(False)
        if self._session_id is not None:
            self._fill_sessions(select=self._session_id)
        self.progress_label.setText(f"采集失败：{exc}")
        show_error(self, "采集轨迹", exc)

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        if not busy:
            self._stop_event = threading.Event()
        self._update_controls()

    # ------------------------------------------------------------------
    # 状态刷新 / 生命周期
    # ------------------------------------------------------------------
    def refresh(self) -> None:
        self._preferred_project_id = self._project_id
        self._fill_points()
        self._fill_sessions(select=self._session_id)
        self.notify.emit("轨迹页面已刷新")

    def _update_controls(self) -> None:
        session = self._selected_session()
        status = str(session["status"]) if session is not None else ""
        running = status == "running"
        paused = status == "paused"
        active = status in ("running", "paused")
        self.new_session_btn.setEnabled(self._project_id is not None and not self._busy)
        self.pause_btn.setEnabled(running and not self._busy)
        self.resume_btn.setEnabled(paused and not self._busy)
        self.finish_btn.setEnabled(active and not self._busy)
        self.collect_btn.setEnabled(
            running
            and not self._busy
            and self.point_combo.currentData() is not None
            and self.trace_service is not None
            and self.trace_service.collect_service is not None
        )
        self.collect_btn.setText("采集中…" if self._busy else "开始采集轨迹")
        self.stop_btn.setEnabled(self._busy)
        self.session_combo.setEnabled(not self._busy)
        self.project_combo.setEnabled(not self._busy)
        self.point_combo.setEnabled(not self._busy)
        self.session_name_edit.setEnabled(not self._busy)
        self.prev_btn.setEnabled(bool(self._rows))
        self.next_btn.setEnabled(bool(self._rows))
        self.play_btn.setEnabled(bool(self._rows))
        self.playback_slider.setEnabled(bool(self._rows))

    def stop(self) -> None:
        """关闭窗口时停止回放定时器并等待采集线程退出。"""
        self._stop_playback()
        self._stop_event.set()
        self.runner.wait(2000)

