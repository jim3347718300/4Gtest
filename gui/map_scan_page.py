"""室内「扫图采样」页：沿路线边走边采，只生成热力图校准样本。

页面边界：
* 采样走 ``MonitorService.sample(point_id=None, persist=False)``，不写点位/轨迹/事件；
* 每次通过 ``HeatmapScanService`` 的 GPS 门控写入 ``t_heatmap_scan``；
* 平面图、GPS 基点与配准仍在「地图布点」维护，本页只读配准结果；
* 测试执行期间禁止开始扫图，扫图期间实时分析页自动暂停。

English boundary: this page orchestrates timers and display only. SQL and GPS
gating live in ``services.heatmap_scan_service``; no point/serving/trace rows are
created here.
"""

from __future__ import annotations

from typing import Any

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from gui.context import AppContext
from gui.map_canvas import MapCanvas, MarkerVisual
from gui.map_image import qimage_from_bytes
from gui.widgets import Card, make_button, set_table_columns, show_error
from gui.workers import TaskRunner
from services.heatmap_scan_service import (
    ScanCapture,
    ScanPosition,
    ScanRecordResult,
    ScanTarget,
)

_RECENT_LIMIT = 200


class MapScanPage(QWidget):
    """GPS 扫图采样（非点位样本，只服务室内热力图）。"""

    notify = pyqtSignal(str)
    project_changed = pyqtSignal(int)
    scan_state_changed = pyqtSignal(bool)
    navigate_requested = pyqtSignal(str)

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.runner = TaskRunner()
        self._project_id: int | None = None
        self._map_id: int | None = None
        self._target: ScanTarget | None = None
        self._base_image = None
        self._markers: list[Any] = []
        self._scan_positions: list[ScanPosition] = []
        self._latest_position: ScanPosition | None = None
        self._running = False
        self._busy = False
        self._execution_running = False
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

        title = QLabel("扫图采样")
        title.setObjectName("sectionTitle")
        subtitle = QLabel(
            "沿路线边走边采：每条记录都带 GPS 和实时射频指标，只用于室内热力图插值；"
            "不会生成测试点位、轨迹或事件。开始前请先在「地图布点」完成 GPS 基点配准。"
        )
        subtitle.setObjectName("sectionSub")
        subtitle.setWordWrap(True)

        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box, 1)
        header.addWidget(QLabel("工程"))
        self.project_combo = QComboBox()
        self.project_combo.setMinimumWidth(300)
        self.project_combo.currentIndexChanged.connect(self._on_project_changed)
        header.addWidget(self.project_combo)
        header.addWidget(QLabel("楼层"))
        self.floor_combo = QComboBox()
        self.floor_combo.setMinimumWidth(130)
        self.floor_combo.currentIndexChanged.connect(self._on_floor_changed)
        header.addWidget(self.floor_combo)
        self.refresh_btn = make_button("刷新")
        self.refresh_btn.clicked.connect(self.refresh)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.start_btn = make_button("开始扫图", primary=True)
        self.start_btn.clicked.connect(self._start_scan)
        toolbar.addWidget(self.start_btn)
        self.stop_btn = make_button("停止扫图", danger=True)
        self.stop_btn.clicked.connect(lambda _checked=False: self._stop_scan())
        toolbar.addWidget(self.stop_btn)
        toolbar.addWidget(QLabel("采样间隔"))
        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(1, 10)
        self.interval_spin.setValue(2)
        self.interval_spin.setSuffix(" 秒")
        toolbar.addWidget(self.interval_spin)
        toolbar.addWidget(QLabel("最大精度"))
        self.accuracy_spin = QSpinBox()
        self.accuracy_spin.setRange(0, 100)
        self.accuracy_spin.setValue(0)
        self.accuracy_spin.setSuffix(" m")
        self.accuracy_spin.setSpecialValueText("不限")
        self.accuracy_spin.setToolTip("0 表示不限制；设置后精度不足的 GPS 样本不落库")
        toolbar.addWidget(self.accuracy_spin)
        self.follow_check = QCheckBox("跟随最新样本")
        self.follow_check.setChecked(True)
        toolbar.addWidget(self.follow_check)
        self.clear_btn = make_button("清空本图扫图")
        self.clear_btn.clicked.connect(self._clear_scan)
        toolbar.addWidget(self.clear_btn)
        toolbar.addStretch(1)
        self.heatmap_btn = make_button("查看热力图")
        self.heatmap_btn.clicked.connect(lambda: self.navigate_requested.emit("indoor"))
        toolbar.addWidget(self.heatmap_btn)
        root.addLayout(toolbar)

        self.scan_status = QLabel("等待开始：请选择已配准的楼层平面图")
        self.scan_status.setObjectName("resultLabel")
        self.scan_status.setWordWrap(True)
        root.addWidget(self.scan_status)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_map_card())
        self.splitter.addWidget(self._build_side_card())
        self.splitter.setSizes([820, 320])
        root.addWidget(self.splitter, 1)
        self._update_buttons()

    def _build_map_card(self) -> Card:
        card = Card(
            "扫图轨迹",
            "滚轮缩放 · 中键拖动 · 双击空白适应窗口；金色点为最新扫图位置",
        )
        self.map_canvas = MapCanvas()
        self.map_canvas.set_edit_mode(False)
        self.map_canvas.set_place_mode(False)
        card.add(self.map_canvas)
        self.map_info = QLabel("请选择工程与楼层")
        self.map_info.setObjectName("cardHint")
        self.map_info.setWordWrap(True)
        card.add(self.map_info)
        self.target_label = QLabel("配准状态：—")
        self.target_label.setObjectName("cardHint")
        self.target_label.setWordWrap(True)
        card.add(self.target_label)
        self.stats_label = QLabel("扫图样本：—")
        self.stats_label.setObjectName("cardHint")
        self.stats_label.setWordWrap(True)
        card.add(self.stats_label)
        return card

    def _build_side_card(self) -> Card:
        card = Card("最新样本", "只写入 t_heatmap_scan；原始点位 / 轨迹 / 事件表不会增加行")
        self.latest_label = QLabel("尚未采样")
        self.latest_label.setObjectName("resultLabel")
        self.latest_label.setWordWrap(True)
        self.latest_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        card.add(self.latest_label)
        self.gps_label = QLabel("GPS：—")
        self.gps_label.setObjectName("cardHint")
        self.gps_label.setWordWrap(True)
        card.add(self.gps_label)
        self.metric_label = QLabel("射频：—")
        self.metric_label.setObjectName("cardHint")
        self.metric_label.setWordWrap(True)
        card.add(self.metric_label)
        self.reason_label = QLabel("跳过原因会显示在这里")
        self.reason_label.setObjectName("cardHint")
        self.reason_label.setWordWrap(True)
        card.add(self.reason_label)

        self.recent_table = QTableWidget(0, 5)
        self.recent_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.recent_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.recent_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.recent_table.setAlternatingRowColors(True)
        self.recent_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.recent_table,
            ["时间", "RSRP", "SINR", "精度", "位置"],
            [104, 62, 62, 62, 88],
        )
        card.add(self.recent_table)
        return card

    # ------------------------------------------------------------------
    # 工程 / 楼层
    # ------------------------------------------------------------------
    def reload_projects(self) -> None:
        previous = self._project_id
        try:
            rows = self.context.project_service.list_projects()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "扫图采样", exc)
            return
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        self.project_combo.addItem("请选择工程", None)
        for row in rows:
            self.project_combo.addItem(
                f"{row['project_no']} · {row['site_name']}",
                int(row["project_id"]),
            )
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
        if self._running:
            self._stop_scan()
        data = self.project_combo.currentData()
        self._project_id = int(data) if data is not None else None
        self._fill_floors()
        if self._project_id is not None:
            self.project_changed.emit(self._project_id)

    def _fill_floors(self) -> None:
        current = self.floor_combo.currentData()
        floors: dict[str, int] = {}
        if self._project_id is not None:
            try:
                floors = self.context.map_service.floors_with_map(self._project_id)
            except Exception:  # noqa: BLE001
                floors = {}
        self.floor_combo.blockSignals(True)
        self.floor_combo.clear()
        self.floor_combo.addItem("请选择楼层", None)
        for floor in sorted(floors):
            self.floor_combo.addItem(floor, floor)
        index = self.floor_combo.findData(current) if current is not None else -1
        if index < 0 and floors:
            index = 1
        self.floor_combo.setCurrentIndex(max(index, 0))
        self.floor_combo.blockSignals(False)
        self._load_floor()

    def _on_floor_changed(self, _index: int = -1) -> None:
        if self._running:
            self._stop_scan()
        self._load_floor()


    # ------------------------------------------------------------------
    # 底图 / 历史轨迹
    # ------------------------------------------------------------------
    def _load_floor(self) -> None:
        self._map_id = None
        self._target = None
        self._base_image = None
        self._markers = []
        self._scan_positions = []
        self._latest_position = None
        self.map_canvas.set_map(None)
        self.map_canvas.set_overlay(None)
        self.map_canvas.set_markers([])
        self.map_canvas.clear_path()
        self.recent_table.setRowCount(0)
        self.latest_label.setText("尚未采样")
        self.gps_label.setText("GPS：—")
        self.metric_label.setText("射频：—")
        self.reason_label.setText("跳过原因会显示在这里")
        self.stats_label.setText("扫图样本：—")
        self._update_buttons()
        project_id = self._project_id
        floor = self.floor_combo.currentData()
        if project_id is None or not floor:
            self.map_info.setText("请选择工程和楼层")
            self.target_label.setText("配准状态：—")
            self.scan_status.setText("等待开始：请选择已配准的楼层平面图")
            return
        try:
            layer = self.context.map_service.floor_map(project_id, str(floor))
            if layer is None:
                self.map_info.setText(f"{floor} 还没有平面图，请先到「地图布点」导入")
                self.target_label.setText("配准状态：—")
                self.scan_status.setText("该楼层没有平面图")
                return
            self._map_id = int(layer["map_id"])
            payload = self.context.map_service.load_map_image(self._map_id)
            self._base_image = qimage_from_bytes(payload.data)
            self.map_canvas.set_map(self._base_image)
            self._markers = list(self.context.map_service.markers(self._map_id))
            self.map_info.setText(
                f"{floor} · {layer['layer_name']} · {payload.width}×{payload.height} 像素"
            )
            try:
                self._target = self.context.heatmap_scan_service.target(
                    project_id, self._map_id
                )
                self.target_label.setText("配准状态：" + self._target.summary())
                self.target_label.setStyleSheet("color:#0f766e;")
            except Exception as exc:  # noqa: BLE001
                self.target_label.setText(f"配准状态：{exc}")
                self.target_label.setStyleSheet("color:#b45309;")
            self._reload_history()
            self._draw_markers()
            self._update_buttons()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "扫图采样", exc)
            self.map_info.setText("扫图页加载失败")
            self._update_buttons()

    def _reload_history(self) -> None:
        if self._project_id is None or self._map_id is None:
            return
        stats = self.context.heatmap_scan_service.stats(self._project_id, self._map_id)
        self.stats_label.setText(stats.summary())
        try:
            self._scan_positions = self.context.heatmap_scan_service.positions(
                self._project_id, self._map_id, limit=2000
            )
        except Exception:  # noqa: BLE001 - 未配准时仍可显示样本数
            self._scan_positions = []
        self._latest_position = self._scan_positions[-1] if self._scan_positions else None
        self._draw_path()
        self._reload_recent()

    def _draw_path(self) -> None:
        on_map = [
            (item.x_norm, item.y_norm)
            for item in self._scan_positions
            if not item.offmap
        ]
        self.map_canvas.set_path(on_map, color="#0f766e", width=2.0)

    def _draw_markers(self) -> None:
        visuals: list[MarkerVisual] = []
        for row in self._markers:
            visuals.append(
                MarkerVisual(
                    marker_id=int(row["marker_id"]),
                    label=str(row["point_name"]),
                    x_norm=float(row["x_norm"]),
                    y_norm=float(row["y_norm"]),
                    color="#2563eb",
                    is_anchor=bool(int(row["gps_anchor"] or 0)),
                    tooltip=f"{row['point_floor']} {row['point_name']}",
                )
            )
        latest = self._latest_position
        if latest is not None and not latest.offmap:
            visuals.append(
                MarkerVisual(
                    marker_id=-1,
                    label="扫图最新",
                    x_norm=latest.x_norm,
                    y_norm=latest.y_norm,
                    color="#f59e0b",
                    tooltip=f"扫图样本 {latest.sample_time}",
                )
            )
        self.map_canvas.set_markers(visuals)


    # ------------------------------------------------------------------
    # 扫图控制
    # ------------------------------------------------------------------
    def _start_scan(self) -> None:
        if self._running:
            return
        if self._execution_running:
            show_error(self, "扫图采样", "自动化测试执行中，暂不能开始扫图")
            return
        if self.context.monitor_service is None:
            show_error(
                self,
                "扫图采样",
                self.context.device_error or "设备服务不可用：请先连接手机并确认 adb 可用",
            )
            return
        if self._project_id is None or self._map_id is None:
            show_error(self, "扫图采样", "请先选择工程、楼层和已配准的平面图")
            return
        try:
            self._target = self.context.heatmap_scan_service.prepare(
                self._project_id, self._map_id
            )
        except Exception as exc:  # noqa: BLE001
            show_error(self, "扫图采样", exc)
            return
        self._running = True
        self._busy = False
        self.timer.setInterval(max(1, self.interval_spin.value()) * 1000)
        self.timer.start()
        self.scan_status.setText(
            f"正在扫图：{self._target.summary()} · 间隔 {self.interval_spin.value()} 秒"
        )
        self.scan_status.setStyleSheet("color:#0f766e;")
        self._update_buttons()
        self.scan_state_changed.emit(True)
        self._tick()

    def _stop_scan(self, *, emit: bool = True) -> None:
        was_running = self._running
        self.timer.stop()
        self._running = False
        if was_running:
            self.scan_status.setText("已停止扫图")
            self.scan_status.setStyleSheet("")
        self._update_buttons()
        if was_running and emit:
            self.scan_state_changed.emit(False)

    def set_execution_running(self, running: bool) -> None:
        """测试执行期间禁止开始扫图；执行开始时自动停掉正在进行的扫图。"""
        flag = bool(running)
        if self._execution_running == flag:
            return
        self._execution_running = flag
        if flag and self._running:
            self._stop_scan()
            self.scan_status.setText("测试执行中，扫图已停止")
        self._update_buttons()

    def _tick(self) -> None:
        if (
            not self._running
            or self._busy
            or self._target is None
            or self.context.monitor_service is None
        ):
            return
        self._busy = True
        target = self._target
        accuracy = float(self.accuracy_spin.value())
        service = self.context.heatmap_scan_service
        monitor = self.context.monitor_service

        def job() -> ScanCapture:
            return service.capture(monitor, target, max_accuracy_m=accuracy)

        self.runner.submit(job, self._on_capture, self._on_capture_error, name="heatmap-scan")

    def _on_capture(self, result: object) -> None:
        self._busy = False
        if not isinstance(result, ScanCapture):
            return
        if result.target is not None and result.target.map_id != self._map_id:
            # 用户已切换楼层/工程：迟到的旧样本不回填到新图。
            return
        snapshot = result.snapshot
        record = result.result
        self.latest_label.setText(
            f"{snapshot.captured_at or '—'} · "
            f"{'已记录' if record.recorded else '未记录'}"
        )
        self.gps_label.setText(self._gps_text(snapshot, record))
        self.metric_label.setText(
            f"RSRP {self._value_text(snapshot.rsrp)} dBm · "
            f"SINR {self._value_text(snapshot.sinr)} dB · "
            f"RSRQ {self._value_text(snapshot.rsrq)} dB · "
            f"PCI {snapshot.pci if snapshot.pci is not None else '—'}"
        )
        self.reason_label.setText(record.reason or "—")
        self.reason_label.setStyleSheet(
            "color:#15803d;" if record.recorded else "color:#b45309;"
        )
        if record.recorded:
            position = ScanPosition(
                scan_id=int(record.scan_id or 0),
                sample_time=record.sample_time,
                x_norm=float(record.x_norm or 0.0),
                y_norm=float(record.y_norm or 0.0),
                rsrp=snapshot.rsrp,
                sinr=snapshot.sinr,
                rsrq=snapshot.rsrq,
                offmap=record.offmap,
            )
            self._scan_positions.append(position)
            self._scan_positions = self._scan_positions[-2000:]
            if not record.offmap:
                self._latest_position = position
            self._draw_path()
            self._draw_markers()
            self._prepend_recent(record, snapshot)
            if self.follow_check.isChecked() and not record.offmap:
                self.map_canvas.center_on_marker(-1)
        if self._project_id is not None and self._map_id is not None:
            stats = self.context.heatmap_scan_service.stats(
                self._project_id, self._map_id
            )
            self.stats_label.setText(stats.summary())
        if self._running:
            self.scan_status.setText(
                f"正在扫图：{self._target.summary() if self._target else ''} · "
                f"间隔 {self.interval_spin.value()} 秒"
            )

    def _on_capture_error(self, exc: BaseException) -> None:
        self._busy = False
        self._stop_scan()
        message = f"扫图采样失败：{exc}"
        self.scan_status.setText(message)
        self.scan_status.setStyleSheet("color:#b91c1c;")
        show_error(self, "扫图采样", exc)


    # ------------------------------------------------------------------
    # 表格 / 清理
    # ------------------------------------------------------------------
    def _prepend_recent(self, record: ScanRecordResult, snapshot: Any) -> None:
        self.recent_table.insertRow(0)
        if record.offmap:
            position_text = "出图"
        elif record.on_map:
            position_text = (
                f"{float(record.x_norm or 0.0) * 100:.0f}% / "
                f"{float(record.y_norm or 0.0) * 100:.0f}%"
            )
        else:
            position_text = "—"
        values = (
            record.sample_time[-8:],
            self._value_text(snapshot.rsrp),
            self._value_text(snapshot.sinr),
            "—" if record.accuracy_h is None else f"{record.accuracy_h:g} m",
            position_text,
        )
        for column, text in enumerate(values):
            item = QTableWidgetItem(text)
            if column == 4:
                item.setForeground(QColor("#b45309" if record.offmap else "#0f766e"))
            self.recent_table.setItem(0, column, item)
        while self.recent_table.rowCount() > _RECENT_LIMIT:
            self.recent_table.removeRow(self.recent_table.rowCount() - 1)

    def _reload_recent(self) -> None:
        self.recent_table.setRowCount(0)
        if self._project_id is None or self._map_id is None:
            return
        try:
            rows = self.context.heatmap_scan_service.recent(
                self._project_id, self._map_id, limit=_RECENT_LIMIT
            )
        except Exception:  # noqa: BLE001
            rows = []
        positions = {item.scan_id: item for item in self._scan_positions}
        self.recent_table.setRowCount(len(rows))
        for row_index, row in enumerate(rows):
            item = positions.get(int(row["scan_id"]))
            if item is not None and item.offmap:
                position_text = "出图"
            elif item is not None:
                position_text = f"{item.x_norm * 100:.0f}% / {item.y_norm * 100:.0f}%"
            else:
                position_text = "—"
            accuracy = row["accuracy_h"]
            values = (
                str(row["sample_time"] or "")[-8:],
                self._value_text(row["rsrp"]),
                self._value_text(row["sinr"]),
                "—" if accuracy is None else f"{float(accuracy):g} m",
                position_text,
            )
            for column, text in enumerate(values):
                self.recent_table.setItem(row_index, column, QTableWidgetItem(text))

    def _clear_scan(self) -> None:
        if self._project_id is None or self._map_id is None:
            return
        if self._running:
            show_error(self, "扫图采样", "请先停止扫图，再清空本图样本")
            return
        answer = QMessageBox.question(
            self,
            "清空扫图样本",
            "确定清空当前平面图的全部扫图样本吗？\n"
            "只删除 t_heatmap_scan，不影响测试点位、轨迹和事件。",
        )
        if answer != QMessageBox.Yes:
            return
        try:
            deleted = self.context.heatmap_scan_service.clear_map(
                self._project_id, self._map_id
            )
        except Exception as exc:  # noqa: BLE001
            show_error(self, "清空扫图样本", exc)
            return
        self._scan_positions = []
        self._latest_position = None
        self._draw_path()
        self._draw_markers()
        self._reload_recent()
        stats = self.context.heatmap_scan_service.stats(
            self._project_id, self._map_id
        )
        self.stats_label.setText(stats.summary())
        self.reason_label.setText(f"已清空 {deleted} 条扫图样本")
        self.notify.emit(f"已清空 {deleted} 条扫图样本")

    # ------------------------------------------------------------------
    # 状态 / 生命周期
    # ------------------------------------------------------------------
    def _update_buttons(self) -> None:
        has_map = self._map_id is not None and self._target is not None
        self.start_btn.setEnabled(
            has_map and not self._running and not self._execution_running
        )
        self.stop_btn.setEnabled(self._running)
        self.interval_spin.setEnabled(not self._running)
        self.accuracy_spin.setEnabled(not self._running)
        self.clear_btn.setEnabled(self._map_id is not None and not self._running)
        self.heatmap_btn.setEnabled(self._map_id is not None)
        self.follow_check.setEnabled(has_map)

    def refresh(self) -> None:
        if self._running:
            self._stop_scan()
        self._fill_floors()

    def stop(self) -> None:
        self._stop_scan()
        self.runner.wait(15000)

    @staticmethod
    def _value_text(value: Any) -> str:
        return "—" if value is None else f"{float(value):g}"

    @staticmethod
    def _gps_text(snapshot: Any, record: ScanRecordResult) -> str:
        gnss = snapshot.gnss
        if record.latitude is not None and record.longitude is not None:
            text = f"{record.latitude:.6f}, {record.longitude:.6f}"
        elif gnss is not None and gnss.has_fix:
            text = f"{float(gnss.latitude):.6f}, {float(gnss.longitude):.6f}"
        else:
            return "GPS：未定位"
        if record.accuracy_h is not None:
            text += f" · 精度 {record.accuracy_h:g} m"
        if gnss is not None and gnss.age_s is not None:
            text += f" · 年龄 {float(gnss.age_s):g} s"
        return "GPS：" + text
