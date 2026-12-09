"""室内热力图页：已配准平面图 + 相对信号热力图。

页面只做选择与展示：
* 楼层来自 ``MapService.floors_with_map``；
* 图层（总体/频段/小区/基站）和数值来自 ``IndoorHeatmapService``；
* 配准状态来自 ``IndoorCalibrationService``（未配准时只显示底图并提示）。

English boundary: this page never writes the database. All edits (GPS 基点、
配准、底图) remain in the map/point page; export is read-only.
"""

from __future__ import annotations

from typing import Any

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QSlider,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from db.models import POINT_STATUS, label_of
from gui.context import AppContext
from gui.indoor_export_dialog import IndoorExportDialog
from gui.indoor_heatmap_renderer import heatmap_legend_image
from gui.map_canvas import MapCanvas, MarkerVisual
from gui.map_image import qimage_from_bytes
from gui.widgets import Card, make_button, set_table_columns, show_error

_STATUS_COLORS = {
    "done": "#15803d",
    "testing": "#1d4ed8",
    "failed": "#b91c1c",
    "skipped": "#6b7280",
    "pending": "#334155",
}


class IndoorMapPage(QWidget):
    """室内相对热力图（只读展示 + 导出）。"""

    notify = pyqtSignal(str)
    project_changed = pyqtSignal(int)
    navigate_requested = pyqtSignal(str)

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self._project_id: int | None = None
        self._map_id: int | None = None
        self._base_image = None
        self._data: Any | None = None
        self._layers: list[Any] = []
        self._markers: list[Any] = []
        self._build_ui()
        self.reload_projects()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("室内相对热力图")
        title.setObjectName("sectionTitle")
        subtitle = QLabel(
            "室外工程继续使用离线地理图；室内在「地图布点」勾选靠窗 GPS 基点并配准后，"
            "这里按总体 / 频段 / 小区 / 基站查看相对热力图"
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
        toolbar.addWidget(QLabel("图层"))
        self.layer_combo = QComboBox()
        self.layer_combo.setMinimumWidth(330)
        self.layer_combo.currentIndexChanged.connect(self._on_layer_changed)
        toolbar.addWidget(self.layer_combo)
        toolbar.addWidget(QLabel("指标"))
        self.metric_combo = QComboBox()
        self.metric_combo.addItem("RSRP（dBm）", "rsrp")
        self.metric_combo.addItem("SINR（dB）", "sinr")
        self.metric_combo.addItem("RSRQ（dB）", "rsrq")
        self.metric_combo.currentIndexChanged.connect(self._on_metric_changed)
        toolbar.addWidget(self.metric_combo)
        toolbar.addWidget(QLabel("透明度"))
        self.opacity_slider = QSlider(Qt.Horizontal)
        self.opacity_slider.setRange(20, 100)
        self.opacity_slider.setValue(80)
        self.opacity_slider.setFixedWidth(120)
        self.opacity_slider.valueChanged.connect(self._on_opacity_changed)
        toolbar.addWidget(self.opacity_slider)
        self.include_scan_check = QCheckBox("包含扫图采样（非点位）")
        self.include_scan_check.setChecked(True)
        self.include_scan_check.setToolTip(
            "扫图样本来自「扫图采样」页，只参与热力图插值，不计入测试点位"
        )
        self.include_scan_check.toggled.connect(self._on_include_scan_changed)
        toolbar.addWidget(self.include_scan_check)
        self.heatmap_btn = make_button("刷新热力图", primary=True)
        self.heatmap_btn.clicked.connect(self._refresh_heatmap)
        toolbar.addWidget(self.heatmap_btn)
        self.scan_btn = make_button("去扫图采样")
        self.scan_btn.clicked.connect(lambda: self.navigate_requested.emit("scan"))
        toolbar.addWidget(self.scan_btn)
        toolbar.addStretch(1)
        self.export_btn = make_button("导出图层…")
        self.export_btn.clicked.connect(self._export_layers)
        toolbar.addWidget(self.export_btn)
        root.addLayout(toolbar)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_map_card())
        self.splitter.addWidget(self._build_side_card())
        self.splitter.setSizes([820, 320])
        root.addWidget(self.splitter, 1)
        self._update_buttons()

    def _build_map_card(self) -> Card:
        card = Card(
            "平面图 / 热力图",
            "滚轮缩放 · 中键拖动 · 双击空白适应窗口；红色弱、绿色强（固定色阶）",
        )
        self.map_canvas = MapCanvas()
        self.map_canvas.set_edit_mode(False)
        self.map_canvas.set_place_mode(False)
        card.add(self.map_canvas)
        self.map_info = QLabel("请选择工程与楼层")
        self.map_info.setObjectName("cardHint")
        self.map_info.setWordWrap(True)
        card.add(self.map_info)
        self.calibration_label = QLabel("配准状态：—")
        self.calibration_label.setObjectName("cardHint")
        self.calibration_label.setWordWrap(True)
        card.add(self.calibration_label)
        self.heatmap_info = QLabel("热力图：—")
        self.heatmap_info.setObjectName("cardHint")
        self.heatmap_info.setWordWrap(True)
        card.add(self.heatmap_info)
        self.legend_label = QLabel("图例：选择图层后显示")
        self.legend_label.setObjectName("cardHint")
        self.legend_label.setWordWrap(True)
        card.add(self.legend_label)
        return card

    def _build_side_card(self) -> Card:
        card = Card("图层与数据", "可导出当前图层，也可一次勾选多个图层批量导出")
        self.summary_label = QLabel("尚未加载")
        self.summary_label.setObjectName("resultLabel")
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        card.add(self.summary_label)
        self.layer_table = QTableWidget(0, 5)
        self.layer_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.layer_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.layer_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.layer_table.setAlternatingRowColors(True)
        self.layer_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.layer_table,
            ["图层", "类型", "样本", "点位", "扫图"],
            [164, 52, 48, 44, 44],
        )
        self.layer_table.itemSelectionChanged.connect(self._on_layer_table_selected)
        card.add(self.layer_table)
        self.calibration_hint = QLabel(
            "勾选 GPS 基点、计算配准：请到「工程与点位 → 采样点配置 → 地图布点」"
        )
        self.calibration_hint.setObjectName("cardHint")
        self.calibration_hint.setWordWrap(True)
        card.add(self.calibration_hint)
        return card

    # ------------------------------------------------------------------
    # 工程 / 楼层
    # ------------------------------------------------------------------
    def reload_projects(self) -> None:
        previous = self._project_id
        try:
            rows = self.context.project_service.list_projects()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "室内热力图", exc)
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
        self._load_floor()

    # ------------------------------------------------------------------
    # 底图 / 图层 / 热力图
    # ------------------------------------------------------------------
    def _load_floor(self) -> None:
        self._map_id = None
        self._base_image = None
        self._data = None
        self._layers = []
        self._markers = []
        self.map_canvas.set_map(None)
        self.map_canvas.set_overlay(None)
        self.map_canvas.set_markers([])
        self.metric_combo.setEnabled(False)
        self.layer_combo.clear()
        self.layer_table.setRowCount(0)
        self.legend_label.setText("图例：选择图层后显示")
        self.legend_label.setPixmap(QPixmap())
        self.heatmap_info.setText("热力图：—")
        self._update_buttons()
        project_id = self._project_id
        floor = self.floor_combo.currentData()
        if project_id is None or not floor:
            self.map_info.setText("请选择工程和楼层")
            self.calibration_label.setText("配准状态：—")
            self.summary_label.setText("尚未加载")
            return
        try:
            layer = self.context.map_service.floor_map(project_id, str(floor))
            if layer is None:
                self.map_info.setText(f"{floor} 还没有平面图，请先到「地图布点」导入")
                self.calibration_label.setText("配准状态：—")
                self.summary_label.setText("该楼层没有平面图")
                return
            self._map_id = int(layer["map_id"])
            payload = self.context.map_service.load_map_image(self._map_id)
            self._base_image = qimage_from_bytes(payload.data)
            self.map_canvas.set_map(self._base_image)
            self._markers = list(self.context.map_service.markers(self._map_id))
            self._draw_markers()
            report = self.context.indoor_calibration_service.status(self._map_id)
            self.calibration_label.setText("配准状态：" + report.summary())
            self.calibration_label.setStyleSheet(
                "color:#15803d;" if report.rank == "excellent"
                else "color:#0f766e;" if report.rank == "good"
                else "color:#b45309;" if report.rank == "usable"
                else "color:#b91c1c;" if report.configured
                else "color:#6b7280;"
            )
            self.summary_label.setText(
                f"{floor} · {layer['layer_name']} · {payload.width}×{payload.height} 像素\n"
                f"布点 {len(self._markers)} 个 · {report.summary()}"
            )
            self.map_info.setText(
                f"{floor} · {layer['layer_name']} · 更新于 {layer['update_time']}"
            )
            self._layers = list(
                self.context.indoor_heatmap_service.list_layers(
                    project_id,
                    self._map_id,
                    include_scan=self._include_scan(),
                )
            )
            self._fill_layer_combo()
            self._fill_layer_table()
            self.metric_combo.setEnabled(True)
            self._update_buttons()
            if report.configured:
                self._refresh_heatmap()
            else:
                self.heatmap_info.setText(
                    "热力图：该楼层尚未完成室内配准，请先在「地图布点」勾选 GPS 基点并重算"
                )
        except Exception as exc:  # noqa: BLE001
            show_error(self, "室内热力图", exc)
            self.map_info.setText("室内热力图加载失败")
            self._update_buttons()

    def _fill_layer_combo(self) -> None:
        current = self.layer_combo.currentData()
        self.layer_combo.blockSignals(True)
        self.layer_combo.clear()
        for layer in self._layers:
            self.layer_combo.addItem(
                f"[{layer.kind_label}] {layer.label}（{layer.sample_count}）",
                layer.key,
            )
        index = self.layer_combo.findData(current) if current is not None else -1
        if index < 0:
            index = self.layer_combo.findData("all")
        self.layer_combo.setCurrentIndex(index if index >= 0 else 0)
        self.layer_combo.blockSignals(False)

    def _fill_layer_table(self) -> None:
        self.layer_table.blockSignals(True)
        self.layer_table.setRowCount(len(self._layers))
        for row_index, layer in enumerate(self._layers):
            values = [
                layer.label,
                layer.kind_label,
                str(layer.sample_count),
                str(layer.point_count),
                str(layer.scan_count),
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if column == 0:
                    item.setData(Qt.UserRole, layer.key)
                    item.setToolTip(layer.detail)
                self.layer_table.setItem(row_index, column, item)
        self.layer_table.blockSignals(False)
        self.layer_table.clearSelection()

    def _on_layer_table_selected(self) -> None:
        row = self.layer_table.currentRow()
        item = self.layer_table.item(row, 0) if row >= 0 else None
        key = item.data(Qt.UserRole) if item is not None else None
        if key is None:
            return
        index = self.layer_combo.findData(key)
        if index >= 0 and index != self.layer_combo.currentIndex():
            self.layer_combo.setCurrentIndex(index)

    def _on_layer_changed(self, _index: int = -1) -> None:
        self._refresh_heatmap()

    def _on_metric_changed(self, _index: int = -1) -> None:
        self._refresh_heatmap()

    def _include_scan(self) -> bool:
        return bool(self.include_scan_check.isChecked())

    def _on_include_scan_changed(self, _checked: bool = False) -> None:
        if self._project_id is None or self._map_id is None:
            return
        current = self._current_layer_key()
        try:
            self._layers = list(
                self.context.indoor_heatmap_service.list_layers(
                    self._project_id,
                    self._map_id,
                    include_scan=self._include_scan(),
                )
            )
        except Exception as exc:  # noqa: BLE001
            self.heatmap_info.setText(f"热力图图层刷新失败：{exc}")
            return
        self._fill_layer_combo()
        self._fill_layer_table()
        index = self.layer_combo.findData(current)
        if index >= 0:
            self.layer_combo.blockSignals(True)
            self.layer_combo.setCurrentIndex(index)
            self.layer_combo.blockSignals(False)
        self._refresh_heatmap()

    def _on_opacity_changed(self, value: int) -> None:
        self.map_canvas.set_overlay_opacity(max(0.2, min(float(value) / 100.0, 1.0)))

    def _current_layer_key(self) -> str:
        return str(self.layer_combo.currentData() or "all")

    def _current_metric(self) -> str:
        return str(self.metric_combo.currentData() or "rsrp")

    def _refresh_heatmap(self) -> None:
        if self._map_id is None or self._project_id is None:
            return
        self.heatmap_info.setText("热力图：正在计算…")
        try:
            data = self.context.indoor_heatmap_service.build_heatmap(
                self._project_id,
                self._map_id,
                self._current_layer_key(),
                self._current_metric(),
                include_scan=self._include_scan(),
            )
        except Exception as exc:  # noqa: BLE001 - 业务提示已足够明确
            self._data = None
            self.map_canvas.set_overlay(None)
            self.legend_label.setPixmap(QPixmap())
            self.legend_label.setText(f"图例：{exc}")
            self.heatmap_info.setText(f"热力图：{exc}")
            return
        self._data = data
        from gui.indoor_heatmap_renderer import heatmap_overlay_image

        overlay = heatmap_overlay_image(data)
        self.map_canvas.set_overlay(
            overlay,
            opacity=max(0.2, min(self.opacity_slider.value() / 100.0, 1.0)),
        )
        self._draw_markers()
        self.legend_label.setText("")
        self.legend_label.setPixmap(QPixmap.fromImage(heatmap_legend_image(data)))
        self.heatmap_info.setText(
            f"热力图：{data.layer_label} · {data.metric_label} · "
            f"{data.point_count} 个点位 / {data.sample_count} 条样本"
            f"（点位 {data.point_sample_count} · 扫图 {data.scan_sample_count}）\n"
            f"数值范围 {data.value_min:.1f} ~ {data.value_max:.1f} {data.unit} · "
            f"配准 {data.calibration_quality or '—'} · "
            f"GPS 回退 {data.unmapped_count} 条 / 点位出图 {data.offmap_count} 条 / "
            f"扫图出图 {data.scan_offmap_count} 条"
        )
        self._update_buttons()

    def _draw_markers(self) -> None:
        visuals: list[MarkerVisual] = []
        for row in self._markers:
            status = str(row["test_status"] or "pending")
            visuals.append(
                MarkerVisual(
                    marker_id=int(row["marker_id"]),
                    label=str(row["point_name"]),
                    x_norm=float(row["x_norm"]),
                    y_norm=float(row["y_norm"]),
                    color=_STATUS_COLORS.get(status, "#2563eb"),
                    is_anchor=bool(int(row["gps_anchor"] or 0)),
                    tooltip=(
                        f"{row['point_floor']} {row['point_name']}\n"
                        f"状态：{label_of(POINT_STATUS, status, status)}\n"
                        + ("GPS 基点：是\n" if int(row["gps_anchor"] or 0) else "")
                        + "室内热力图页为只读展示"
                    ),
                )
            )
        self.map_canvas.set_markers(visuals)

    def _update_buttons(self) -> None:
        has_map = self._map_id is not None
        self.layer_combo.setEnabled(has_map and bool(self._layers))
        self.metric_combo.setEnabled(has_map)
        self.heatmap_btn.setEnabled(has_map)
        self.export_btn.setEnabled(has_map)
        self.opacity_slider.setEnabled(has_map)

    def refresh(self) -> None:
        self._fill_floors()

    def stop(self) -> None:
        """页面没有后台任务；保留统一页面接口。"""

    def _export_layers(self) -> None:
        if self._map_id is None or self._project_id is None:
            show_error(self, "导出室内热力图", "请先选择已配准的楼层平面图")
            return
        dialog = IndoorExportDialog(
            self.context,
            self._project_id,
            self._map_id,
            current_layer=self._current_layer_key(),
            metric=self._current_metric(),
            include_scan=self._include_scan(),
            parent=self,
        )
        dialog.notify.connect(self.notify)
        dialog.exec_()
