"""采样点配置页：楼层配置（底层/顶层必测 + 隔层抽测）、点位模板、批量初始化。"""

from __future__ import annotations

import sqlite3

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from db.exceptions import DuplicateRecordError
from db.models import MAP_SOURCE_FORMAT, OPERATOR, POINT_STATUS, POINT_TYPE, PROJECT_STATUS, label_of
from gui.context import AppContext
from gui.map_canvas import MapCanvas, MarkerVisual
from gui.map_image import (
    CAD_HINT,
    FILE_DIALOG_FILTER,
    PDF_AVAILABLE,
    PDF_HINT,
    is_pdf_path,
    pdf_page_count,
    qimage_from_bytes,
    rasterize,
)
from gui.widgets import (
    Card,
    confirm,
    format_coord,
    make_button,
    set_table_columns,
    show_error,
    show_info,
)
from gui.workers import TaskRunner
from services.map_service import DEFAULT_LAYER_NAME
from services.point_template_service import (
    ALLOWED_INTERVALS,
    DEFAULT_INTERVAL,
    Floor,
    FloorPlan,
    TemplateSet,
)

_STATUS_COLORS = {
    "done": "#15803d",
    "testing": "#1d4ed8",
    "failed": "#b91c1c",
    "skipped": "#6b7280",
    "pending": "#334155",
}


class PointDialog(QDialog):
    """新增单个采样点（批量初始化之外的补点入口）。"""

    def __init__(self, floors: list[str], default_floor: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("新增采样点")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 14)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)
        self.floor_combo = QComboBox()
        self.floor_combo.setEditable(True)
        for floor in floors:
            self.floor_combo.addItem(floor)
        if default_floor:
            index = self.floor_combo.findText(default_floor)
            if index >= 0:
                self.floor_combo.setCurrentIndex(index)
            else:
                self.floor_combo.setEditText(default_floor)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("例如 会议室1 / 自定义点位4")
        self.type_combo = QComboBox()
        for code, label in POINT_TYPE.items():
            self.type_combo.addItem(label, code)
        self.desc_edit = QLineEdit()
        self.desc_edit.setPlaceholderText("位置描述（可选）")
        form.addRow("楼层 *", self.floor_combo)
        form.addRow("点位名称 *", self.name_edit)
        form.addRow("点位类型", self.type_combo)
        form.addRow("位置描述", self.desc_edit)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, str, str, str]:
        return (
            self.floor_combo.currentText().strip(),
            self.name_edit.text().strip(),
            str(self.type_combo.currentData()),
            self.desc_edit.text().strip(),
        )

    def accept(self) -> None:
        floor, name, _type, _desc = self.values()
        if not floor:
            show_error(self, "新增采样点", "楼层不能为空")
            return
        if not name:
            show_error(self, "新增采样点", "点位名称不能为空")
            return
        try:
            Floor.parse(floor)
        except ValueError as exc:
            show_error(self, "新增采样点", exc)
            return
        super().accept()


class PointPage(QWidget):
    """楼层 / 点位模板 / 批量初始化（写入 t_sample_point 全部经 DAO）。"""

    project_changed = pyqtSignal(int)
    notify = pyqtSignal(str)

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.runner = TaskRunner()
        self._project_id: int | None = None
        self._plan = FloorPlan.from_counts(1, 5, DEFAULT_INTERVAL)
        self._templates = TemplateSet()
        self._checked: set[str] = {floor.name for floor in self._plan.selected}
        self._filling = False
        self._points: dict[int, sqlite3.Row] = {}
        # 地图布点状态（map_id 为空表示当前楼层还没有平面图）
        self._map_id: int | None = None
        self._map_markers: dict[int, dict[str, object]] = {}
        self._map_points: list[sqlite3.Row] = []
        self._map_selected_marker: int | None = None
        self._filling_marker_table = False
        self._build_ui()
        self._fill_template_table()
        self._fill_floor_table()
        self.reload_projects()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("采样点配置")
        title.setObjectName("sectionTitle")
        subtitle = QLabel("底层/顶层必测，中间层每隔 3~4 层抽测一层；每层默认 9 个固定点位 + 3 个自定义点位")
        subtitle.setObjectName("sectionSub")
        subtitle.setWordWrap(True)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_box.addWidget(title)
        title_box.addWidget(subtitle)

        header = QHBoxLayout()
        header.addLayout(title_box, 1)
        header.addWidget(QLabel("当前工程："))
        self.project_combo = QComboBox()
        self.project_combo.setMinimumWidth(320)
        self.project_combo.currentIndexChanged.connect(self._on_project_changed)
        self.reload_btn = make_button("刷新工程")
        self.reload_btn.clicked.connect(self.reload_projects)
        header.addWidget(self.project_combo)
        header.addWidget(self.reload_btn)
        root.addLayout(header)

        self.project_info = QLabel("请选择工程")
        self.project_info.setObjectName("cardHint")
        root.addWidget(self.project_info)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_config_tab(), "楼层 / 点位")
        self.tabs.addTab(self._build_map_tab(), "地图布点")
        root.addWidget(self.tabs, 1)

    def _build_config_tab(self) -> QWidget:
        """第一个 Tab：楼层配置 + 点位模板 + 已配置点位（原有界面原样保留）。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)

        upper = QSplitter(Qt.Horizontal)
        upper.setChildrenCollapsible(False)
        upper.addWidget(self._build_floor_card())
        upper.addWidget(self._build_template_card())
        upper.setSizes([560, 620])

        main_split = QSplitter(Qt.Vertical)
        main_split.setChildrenCollapsible(False)
        main_split.addWidget(upper)
        main_split.addWidget(self._build_points_card())
        main_split.setSizes([430, 280])
        layout.addWidget(main_split, 1)
        return page

    # ------------------------------------------------------------------
    # 楼层配置
    # ------------------------------------------------------------------
    def _build_floor_card(self) -> Card:
        card = Card("楼层配置", "地下填 B1、B2；地上填 1F、2F")
        controls = QHBoxLayout()
        controls.setSpacing(6)
        controls.addWidget(QLabel("地下"))
        self.basement_spin = QSpinBox()
        self.basement_spin.setRange(0, 9)
        self.basement_spin.setValue(1)
        self.basement_spin.setSuffix(" 层")
        controls.addWidget(self.basement_spin)
        controls.addWidget(QLabel("地上"))
        self.above_spin = QSpinBox()
        self.above_spin.setRange(1, 99)
        self.above_spin.setValue(5)
        self.above_spin.setSuffix(" 层")
        controls.addWidget(self.above_spin)
        controls.addWidget(QLabel("抽测间隔"))
        self.interval_combo = QComboBox()
        for value in ALLOWED_INTERVALS:
            self.interval_combo.addItem(f"{value} 层", value)
        self.interval_combo.currentIndexChanged.connect(self._on_interval_changed)
        controls.addWidget(self.interval_combo)
        self.generate_btn = make_button("生成楼层", primary=True)
        self.generate_btn.clicked.connect(self._generate_floors)
        controls.addWidget(self.generate_btn)
        controls.addStretch(1)
        card.add_layout(controls)

        self.floor_table = QTableWidget(0, 5)
        self.floor_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.floor_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.floor_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.floor_table.setAlternatingRowColors(True)
        self.floor_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.floor_table, ["测", "楼层", "类型", "规范标记", "已有点位"], [42, 80, 80, 110, 80]
        )
        self.floor_table.itemChanged.connect(self._on_floor_item_changed)
        card.add(self.floor_table)

        add_row = QHBoxLayout()
        add_row.setSpacing(6)
        self.floor_edit = QLineEdit()
        self.floor_edit.setPlaceholderText("自定义楼层，如 B3 / 13F / 设备层")
        self.floor_edit.returnPressed.connect(self._add_floor)
        self.add_floor_btn = make_button("添加楼层")
        self.add_floor_btn.clicked.connect(self._add_floor)
        self.remove_floor_btn = make_button("删除楼层", danger=True)
        self.remove_floor_btn.clicked.connect(self._remove_floor)
        self.rule_btn = make_button("按规范勾选")
        self.rule_btn.clicked.connect(self._apply_rule)
        self.load_floors_btn = make_button("从工程加载")
        self.load_floors_btn.clicked.connect(self._load_floors_from_project)
        add_row.addWidget(self.floor_edit, 1)
        for widget in (
            self.add_floor_btn, self.remove_floor_btn, self.rule_btn, self.load_floors_btn
        ):
            add_row.addWidget(widget)
        card.add_layout(add_row)

        self.rule_label = QLabel(self._plan.rule_text())
        self.rule_label.setObjectName("cardHint")
        self.rule_label.setWordWrap(True)
        card.add(self.rule_label)
        return card

    # ------------------------------------------------------------------
    # 点位模板
    # ------------------------------------------------------------------
    def _build_template_card(self) -> Card:
        card = Card("点位模板", "默认 9 个固定点位 + 3 个自定义点位，可重命名 / 增删")
        self.tpl_table = QTableWidget(0, 4)
        self.tpl_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tpl_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tpl_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tpl_table.setAlternatingRowColors(True)
        self.tpl_table.verticalHeader().setVisible(False)
        set_table_columns(self.tpl_table, ["点位名称", "点位类型", "位置描述", "来源"], [130, 92, 210, 58])
        card.add(self.tpl_table)

        tpl_row = QHBoxLayout()
        tpl_row.setSpacing(6)
        self.rename_tpl_btn = make_button("重命名")
        self.rename_tpl_btn.clicked.connect(self._rename_template)
        self.add_tpl_btn = make_button("新增点位")
        self.add_tpl_btn.clicked.connect(self._add_template)
        self.remove_tpl_btn = make_button("删除", danger=True)
        self.remove_tpl_btn.clicked.connect(self._remove_template)
        self.reset_tpl_btn = make_button("恢复默认")
        self.reset_tpl_btn.clicked.connect(self._reset_templates)
        for widget in (self.rename_tpl_btn, self.add_tpl_btn, self.remove_tpl_btn, self.reset_tpl_btn):
            tpl_row.addWidget(widget)
        tpl_row.addStretch(1)
        card.add_layout(tpl_row)

        self.preview_label = QLabel("请选择工程后查看初始化预览")
        self.preview_label.setObjectName("cardHint")
        self.preview_label.setWordWrap(True)
        card.add(self.preview_label)

        init_row = QHBoxLayout()
        init_row.setSpacing(8)
        self.init_btn = make_button("批量初始化点位", primary=True)
        self.init_btn.clicked.connect(self._initialize_points)
        self.init_btn.setEnabled(False)
        self.points_refresh_btn = make_button("刷新点位列表")
        self.points_refresh_btn.clicked.connect(self.refresh_points)
        init_row.addWidget(self.init_btn)
        init_row.addWidget(self.points_refresh_btn)
        init_row.addStretch(1)
        card.add_layout(init_row)

        self.result_label = QLabel("尚未执行批量初始化")
        self.result_label.setObjectName("cardHint")
        self.result_label.setWordWrap(True)
        card.add(self.result_label)
        return card

    # ------------------------------------------------------------------
    # 已配置点位
    # ------------------------------------------------------------------
    def _build_points_card(self) -> Card:
        card = Card("已配置点位", "批量初始化后可在这里补点 / 重命名 / 删除")
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("楼层"))
        self.point_floor_combo = QComboBox()
        self.point_floor_combo.setMinimumWidth(120)
        self.point_floor_combo.currentIndexChanged.connect(self.refresh_points)
        row.addWidget(self.point_floor_combo)
        row.addStretch(1)
        self.add_point_btn = make_button("新增点位", primary=True)
        self.add_point_btn.clicked.connect(self._add_point)
        self.rename_point_btn = make_button("重命名")
        self.rename_point_btn.clicked.connect(self._rename_point)
        self.delete_point_btn = make_button("删除", danger=True)
        self.delete_point_btn.clicked.connect(self._delete_point)
        for widget in (self.add_point_btn, self.rename_point_btn, self.delete_point_btn):
            row.addWidget(widget)
        card.add_layout(row)

        self.point_table = QTableWidget(0, 7)
        self.point_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.point_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.point_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.point_table.setAlternatingRowColors(True)
        self.point_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.point_table,
            ["楼层", "点位名称", "点位类型", "测试状态", "地图", "GPS坐标", "位置描述"],
            [70, 170, 100, 80, 70, 200, 240],
        )
        card.add(self.point_table)
        return card

    # ------------------------------------------------------------------
    # 地图布点（第二个 Tab）
    # ------------------------------------------------------------------
    def _build_map_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        toolbar.addWidget(QLabel("楼层"))
        self.map_floor_combo = QComboBox()
        self.map_floor_combo.setMinimumWidth(130)
        self.map_floor_combo.currentIndexChanged.connect(self._on_map_floor_changed)
        toolbar.addWidget(self.map_floor_combo)
        self.map_import_btn = make_button("导入平面图", primary=True, tooltip="支持 PNG/JPG/BMP/TIFF/PDF")
        self.map_import_btn.clicked.connect(self._import_map)
        self.map_replace_btn = make_button("更换平面图", tooltip="换图后已布好的点位仍然保留")
        self.map_replace_btn.clicked.connect(self._replace_map)
        self.map_delete_btn = make_button("删除平面图", danger=True)
        self.map_delete_btn.clicked.connect(self._delete_map)
        for widget in (self.map_import_btn, self.map_replace_btn, self.map_delete_btn):
            toolbar.addWidget(widget)
        toolbar.addStretch(1)
        self.map_fit_btn = make_button("适应窗口")
        self.map_fit_btn.clicked.connect(lambda: self.map_canvas.fit_to_window())
        self.map_zoom_in_btn = make_button("放大")
        self.map_zoom_in_btn.clicked.connect(lambda: self.map_canvas.zoom_in())
        self.map_zoom_out_btn = make_button("缩小")
        self.map_zoom_out_btn.clicked.connect(lambda: self.map_canvas.zoom_out())
        self.map_place_btn = make_button("标点模式", tooltip="在图上点一下，依次摆放该楼层未布的点位")
        self.map_place_btn.setCheckable(True)
        self.map_place_btn.toggled.connect(self._on_place_mode)
        for widget in (
            self.map_fit_btn, self.map_zoom_in_btn, self.map_zoom_out_btn, self.map_place_btn
        ):
            toolbar.addWidget(widget)
        layout.addLayout(toolbar)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)

        map_card = Card("平面图", "滚轮缩放 · 中键拖动 · 双击空白适应窗口")
        self.map_canvas = MapCanvas()
        self.map_canvas.map_clicked.connect(self._on_map_clicked)
        self.map_canvas.marker_clicked.connect(self._on_marker_clicked)
        self.map_canvas.marker_moved.connect(self._on_marker_moved)
        map_card.add(self.map_canvas)
        self.map_info_label = QLabel("请选择工程和楼层")
        self.map_info_label.setObjectName("cardHint")
        self.map_info_label.setWordWrap(True)
        map_card.add(self.map_info_label)
        self.map_progress_label = QLabel("—")
        self.map_progress_label.setObjectName("cardHint")
        map_card.add(self.map_progress_label)
        split.addWidget(map_card)

        marker_card = Card("点位布点", "选中一行后点「定位标记」；拖标记可微调位置")
        self.marker_table = QTableWidget(0, 3)
        self.marker_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.marker_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.marker_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.marker_table.setAlternatingRowColors(True)
        self.marker_table.verticalHeader().setVisible(False)
        set_table_columns(self.marker_table, ["点位名称", "布点", "GPS基点"], [170, 70, 82])
        self.marker_table.itemDoubleClicked.connect(self._locate_marker_row)
        self.marker_table.itemSelectionChanged.connect(self._on_marker_row_changed)
        self.marker_table.itemChanged.connect(self._on_marker_check_changed)
        marker_card.add(self.marker_table)

        marker_row = QHBoxLayout()
        marker_row.setSpacing(6)
        self.map_locate_btn = make_button("定位标记")
        self.map_locate_btn.clicked.connect(self._locate_marker)
        self.map_remove_marker_btn = make_button("删除标记", danger=True)
        self.map_remove_marker_btn.clicked.connect(self._remove_marker)
        marker_row.addWidget(self.map_locate_btn)
        marker_row.addWidget(self.map_remove_marker_btn)
        marker_row.addStretch(1)
        marker_card.add_layout(marker_row)

        calibration_row = QHBoxLayout()
        calibration_row.setSpacing(6)
        self.calibration_label = QLabel("配准状态：—")
        self.calibration_label.setObjectName("cardHint")
        self.calibration_label.setWordWrap(True)
        self.calibration_btn = make_button(
            "重新计算室内配准",
            tooltip="至少勾选 3 个靠窗 GPS 基点；推荐 4~6 个且分布在不同方向",
        )
        self.calibration_btn.clicked.connect(self._recalculate_calibration)
        calibration_row.addWidget(self.calibration_label, 1)
        calibration_row.addWidget(self.calibration_btn)
        marker_card.add_layout(calibration_row)
        split.addWidget(marker_card)
        split.setSizes([780, 300])
        layout.addWidget(split, 1)

        self._update_map_buttons()
        return page

    # ------------------------------------------------------------------
    # 工程切换
    # ------------------------------------------------------------------
    def reload_projects(self) -> None:
        previous = self._project_id
        try:
            rows = self.context.project_service.list_projects()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "采样点配置", exc)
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
        if self._project_id is None:
            self.project_info.setText("请选择工程后再配置采样点")
            self._fill_floor_table()
            self._fill_points_floor_filter()
            self.refresh_points()
            self._update_preview()
            self._refresh_map_tab()
            return
        row = self.context.project_service.get_project(self._project_id)
        if row is None:
            self.project_info.setText("工程不存在，请刷新列表")
            return
        self.project_info.setText(
            f"{row['project_no']} · {row['site_name']} · "
            f"运营商 {label_of(OPERATOR, row['operator'], '未指定')} · "
            f"状态 {label_of(PROJECT_STATUS, row['status'], str(row['status']))} · "
            f"测试规范 {row['test_spec'] or '—'}"
        )
        self._load_floors_from_project(silent=True)
        self.project_changed.emit(self._project_id)
        self._fill_points_floor_filter()
        self.refresh_points()
        self._refresh_map_tab()

    # ------------------------------------------------------------------
    # 地图布点：数据加载与状态
    # ------------------------------------------------------------------
    def _refresh_map_tab(self) -> None:
        """工程切换后重建楼层下拉（点位楼层 ∪ 已有平面图楼层）。"""
        current = self.map_floor_combo.currentData()
        floors: list[str] = []
        with_map: dict[str, int] = {}
        if self._project_id is not None:
            try:
                floors = [
                    str(item["floor"])
                    for item in self.context.point_service.floor_stats(self._project_id)
                    if item["floor"]
                ]
                with_map = self.context.map_service.floors_with_map(self._project_id)
            except Exception as exc:  # noqa: BLE001
                show_error(self, "地图布点", exc)
                return
        merged = sorted(set(floors) | set(with_map))
        self.map_floor_combo.blockSignals(True)
        self.map_floor_combo.clear()
        self.map_floor_combo.addItem("请选择楼层", None)
        for floor in merged:
            suffix = "（已有图）" if floor in with_map else ""
            self.map_floor_combo.addItem(f"{floor}{suffix}", floor)
        index = self.map_floor_combo.findData(current) if current is not None else -1
        if index < 0 and merged:
            index = 1
        self.map_floor_combo.setCurrentIndex(max(index, 0))
        self.map_floor_combo.blockSignals(False)
        self._load_floor_map()

    def _on_map_floor_changed(self, _index: int = -1) -> None:
        self._load_floor_map()

    def _load_floor_map(self) -> None:
        self._map_id = None
        self._map_markers = {}
        self._map_points = []
        self._map_selected_marker = None
        self.marker_table.setRowCount(0)
        self.map_canvas.set_map(None)
        self._update_calibration_label()
        project_id = self._project_id
        floor = self.map_floor_combo.currentData()
        if project_id is None or not floor:
            self.map_info_label.setText("请选择工程和楼层")
            self.map_progress_label.setText("—")
            self._update_map_buttons()
            return
        try:
            self._map_points = list(self.context.point_service.list_points(project_id, floor))
            layer = self.context.map_service.floor_map(project_id, floor)
            if layer is None:
                self._fill_marker_table()
                self.map_info_label.setText(
                    f"{floor} 还没有平面图：点「导入平面图」选择 PNG/JPG/BMP/TIFF/PDF"
                    "（DXF/DWG 请先在 CAD 里另存为 PDF/PNG）"
                )
                self._update_map_progress()
                self._update_map_buttons()
                self._update_calibration_label()
                return
            self._map_id = int(layer["map_id"])
            payload = self.context.map_service.load_map_image(self._map_id)
            self.map_canvas.set_map(qimage_from_bytes(payload.data))
            self._map_markers = {
                int(row["point_id"]): {
                    "marker_id": int(row["marker_id"]),
                    "point_id": int(row["point_id"]),
                    "x_norm": float(row["x_norm"]),
                    "y_norm": float(row["y_norm"]),
                    "gps_anchor": int(row["gps_anchor"] or 0),
                }
                for row in self.context.map_service.markers(self._map_id)
            }
        except Exception as exc:  # noqa: BLE001 - 服务层异常直接展示
            show_error(self, "地图布点", exc)
            self.map_info_label.setText("平面图加载失败")
            self._update_map_progress()
            self._update_map_buttons()
            return
        self._draw_markers()
        self._fill_marker_table()
        self._update_map_progress()
        self._update_map_buttons()
        self._update_calibration_label()
        pages = (
            f"第 {payload.source_page}/{payload.page_count} 页 · "
            if payload.page_count > 1
            else ""
        )
        self.map_info_label.setText(
            f"{floor} · {layer['layer_name']} · "
            f"{label_of(MAP_SOURCE_FORMAT, layer['source_format'], str(layer['source_format']))}"
            f" · {pages}{payload.width}×{payload.height} 像素"
            f" · {int(layer['byte_size'] or 0) / 1024:.0f} KB"
            f" · 更新于 {layer['update_time']}"
        )

    def _draw_markers(self) -> None:
        visuals: list[MarkerVisual] = []
        for row in self._map_points:
            marker = self._map_markers.get(int(row["point_id"]))
            if marker is None:
                continue
            status = str(row["test_status"])
            visuals.append(
                MarkerVisual(
                    marker_id=int(marker["marker_id"]),
                    label=str(row["point_name"]),
                    x_norm=float(marker["x_norm"]),
                    y_norm=float(marker["y_norm"]),
                    color=_STATUS_COLORS.get(status, "#2563eb"),
                    is_anchor=bool(int(marker.get("gps_anchor") or 0)),
                    tooltip=(
                        f"{row['floor']} {row['point_name']}\n"
                        f"状态：{label_of(POINT_STATUS, status, status)}\n"
                        + (
                            "GPS 基点：是（配准控制点）\n"
                            if int(marker.get("gps_anchor") or 0)
                            else ""
                        )
                        + "拖动标记可调整位置"
                    ),
                )
            )
        self.map_canvas.set_markers(visuals)

    def _fill_marker_table(self) -> None:
        self._map_selected_marker = None
        self._filling_marker_table = True
        try:
            self.marker_table.setRowCount(len(self._map_points))
            for row_index, row in enumerate(self._map_points):
                point_id = int(row["point_id"])
                marker = self._map_markers.get(point_id)
                name_item = QTableWidgetItem(str(row["point_name"]))
                name_item.setData(Qt.UserRole, point_id)
                state_item = QTableWidgetItem("已布点" if marker is not None else "未布点")
                state_item.setForeground(QColor("#15803d" if marker is not None else "#b91c1c"))
                anchor_item = QTableWidgetItem()
                anchor_item.setData(Qt.UserRole, point_id)
                if marker is None:
                    anchor_item.setText("—")
                    anchor_item.setFlags(Qt.ItemIsEnabled)
                    anchor_item.setForeground(QColor("#9ca3af"))
                    anchor_item.setToolTip("先在图上布点，才能设为 GPS 基点")
                else:
                    anchor_item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
                    anchor_item.setCheckState(
                        Qt.Checked if int(marker.get("gps_anchor") or 0) else Qt.Unchecked
                    )
                    anchor_item.setToolTip(
                        "靠窗 GPS 基点：勾选后参与室内相似变换配准（至少 3 个）"
                    )
                self.marker_table.setItem(row_index, 0, name_item)
                self.marker_table.setItem(row_index, 1, state_item)
                self.marker_table.setItem(row_index, 2, anchor_item)
        finally:
            self._filling_marker_table = False

    def _on_marker_check_changed(self, item: QTableWidgetItem) -> None:
        if self._filling_marker_table or item.column() != 2:
            return
        point_id = item.data(Qt.UserRole)
        marker = self._map_markers.get(int(point_id)) if point_id is not None else None
        if marker is None:
            return
        target = item.checkState() == Qt.Checked
        try:
            actual = self.context.indoor_calibration_service.set_anchor_flag(
                int(marker["marker_id"]), target
            )
        except Exception as exc:  # noqa: BLE001
            show_error(self, "GPS 基点", exc)
            self._fill_marker_table()
            self._update_calibration_label()
            return
        marker["gps_anchor"] = 1 if actual else 0
        self._draw_markers()
        self._update_calibration_label()
        self.notify.emit(
            f"{'已设为' if actual else '已取消'} GPS 基点：{self._point_name(point_id)}"
        )

    def _point_name(self, point_id: object) -> str:
        for row in self._map_points:
            if int(row["point_id"]) == int(point_id):
                return str(row["point_name"])
        return f"点位 #{point_id}"

    def _update_calibration_label(self) -> None:
        if self._map_id is None:
            self.calibration_label.setText("配准状态：请先导入平面图")
            self.calibration_label.setStyleSheet("")
            return
        try:
            report = self.context.indoor_calibration_service.status(self._map_id)
        except Exception as exc:  # noqa: BLE001 - 仅状态显示
            self.calibration_label.setText(f"配准状态：读取失败（{exc}）")
            self.calibration_label.setStyleSheet("color:#b91c1c;")
            return
        colors = {
            "excellent": "#15803d",
            "good": "#0f766e",
            "usable": "#b45309",
            "low": "#b91c1c",
            "none": "#6b7280",
        }
        self.calibration_label.setText("配准状态：" + report.summary())
        self.calibration_label.setStyleSheet(
            f"color:{colors.get(report.rank, '#6b7280')};"
        )

    def _recalculate_calibration(self) -> None:
        if self._map_id is None:
            show_error(self, "室内配准", "请先导入平面图")
            return
        try:
            report = self.context.indoor_calibration_service.calibrate(self._map_id)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "室内配准", exc)
            self._update_calibration_label()
            return
        self._update_calibration_label()
        if report.skipped:
            self.notify.emit(
                f"室内配准完成；{len(report.skipped)} 个基点因没有 GPS 被跳过"
            )
        else:
            self.notify.emit(report.summary())
        self._load_floor_map()

    def _update_map_progress(self) -> None:
        total = len(self._map_points)
        if not total:
            self.map_progress_label.setText("该楼层还没有采样点，请先在「楼层 / 点位」里批量初始化")
            return
        placed = sum(
            1 for row in self._map_points if int(row["point_id"]) in self._map_markers
        )
        self.map_progress_label.setText(f"已布点 {placed}/{total}")

    def _marker_for_row(self, row: int) -> dict[str, object] | None:
        if row < 0 or row >= len(self._map_points):
            return None
        return self._map_markers.get(int(self._map_points[row]["point_id"]))

    def _update_map_buttons(self) -> None:
        has_scope = (
            self._project_id is not None and self.map_floor_combo.currentData() is not None
        )
        has_map = self._map_id is not None
        self.map_import_btn.setEnabled(has_scope)
        for widget in (
            self.map_replace_btn,
            self.map_delete_btn,
            self.map_fit_btn,
            self.map_zoom_in_btn,
            self.map_zoom_out_btn,
            self.map_place_btn,
        ):
            widget.setEnabled(has_map)
        if not has_map and self.map_place_btn.isChecked():
            self.map_place_btn.setChecked(False)
        marker = self._marker_for_row(self.marker_table.currentRow())
        self.map_locate_btn.setEnabled(marker is not None)
        self.map_remove_marker_btn.setEnabled(marker is not None)
        self.calibration_btn.setEnabled(has_map)

    # ------------------------------------------------------------------
    # 地图布点：导入 / 更换 / 删除
    # ------------------------------------------------------------------
    def _import_map(self) -> None:
        self._start_import(replace=False)

    def _replace_map(self) -> None:
        self._start_import(replace=True)

    def _start_import(self, replace: bool) -> None:
        if self._project_id is None or self.map_floor_combo.currentData() is None:
            show_error(self, "导入平面图", "请先选择工程和楼层")
            return
        path, _selected = QFileDialog.getOpenFileName(
            self, "选择平面图", "", FILE_DIALOG_FILTER
        )
        if not path:
            return
        if path.lower().endswith((".dxf", ".dwg")):
            show_info(self, "导入平面图", CAD_HINT)
            return
        page = 1
        if is_pdf_path(path):
            if not PDF_AVAILABLE:
                show_error(self, "导入平面图", PDF_HINT)
                return
            try:
                total = pdf_page_count(path)
            except Exception as exc:  # noqa: BLE001
                show_error(self, "导入平面图", exc)
                return
            if total > 1:
                page, ok = QInputDialog.getInt(
                    self,
                    "选择 PDF 页码",
                    f"该 PDF 共 {total} 页，请选择要导入的页码：",
                    1,
                    1,
                    total,
                )
                if not ok:
                    return
        self.map_info_label.setText("正在处理平面图，请稍候…")
        self.map_import_btn.setEnabled(False)
        self.map_replace_btn.setEnabled(False)
        project_id = int(self._project_id)
        floor = str(self.map_floor_combo.currentData())
        self.runner.submit(
            lambda: rasterize(path, page=page),
            lambda raster: self._finish_import(raster, replace, project_id, floor),
            self._on_import_failed,
            name="rasterize-map",
        )

    def _on_import_failed(self, exc: BaseException) -> None:
        self._update_map_buttons()
        self.map_info_label.setText("平面图处理失败")
        show_error(self, "导入平面图", exc)

    def _finish_import(self, raster, replace: bool, project_id: int, floor: str) -> None:
        if project_id is None or not floor:
            self._update_map_buttons()
            return
        try:
            existing = self.context.map_service.floor_map(project_id, floor)
        except Exception as exc:  # noqa: BLE001
            self._on_import_failed(exc)
            return
        if existing is not None and not replace:
            if not confirm(
                self,
                "导入平面图",
                f"{floor} 已有平面图，是否用新图替换？\n（已布好的点位会保留）",
            ):
                self._update_map_buttons()
                return
            replace = True
        layer_name = (
            str(existing["layer_name"]) if existing is not None else DEFAULT_LAYER_NAME
        )
        try:
            result = self.context.map_service.import_floor_map(
                project_id,
                floor,
                raster.data,
                source_format=raster.source_format,
                layer_name=layer_name,
                original_name=raster.original_name,
                source_page=raster.source_page,
                page_count=raster.page_count,
                render_meta={
                    "renderer": "pypdfium2" if raster.source_format == "pdf" else "qt",
                    "page": raster.source_page,
                    "pages": raster.page_count,
                    "width": raster.width,
                    "height": raster.height,
                },
                replace=replace,
            )
        except DuplicateRecordError:
            self._update_map_buttons()
            show_error(self, "导入平面图", f"{floor} 已有同名图层，请点「更换平面图」")
            return
        except Exception as exc:  # noqa: BLE001
            self._on_import_failed(exc)
            return
        self.notify.emit(result.summary())
        if self._project_id == project_id:
            self._refresh_map_tab()
            self.refresh_points()

    def _delete_map(self) -> None:
        if self._map_id is None:
            return
        floor = self.map_floor_combo.currentData()
        if not confirm(
            self,
            "删除平面图",
            f"确定删除 {floor} 的平面图？\n图上的点位标记会一并删除（采样点本身不受影响）。",
            danger=True,
        ):
            return
        try:
            result = self.context.map_service.delete_floor_map(self._map_id)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "删除平面图", exc)
            return
        self.notify.emit(result.summary())
        self._refresh_map_tab()
        self.refresh_points()

    # ------------------------------------------------------------------
    # 地图布点：标记交互
    # ------------------------------------------------------------------
    def _on_place_mode(self, checked: bool) -> None:
        self.map_canvas.set_place_mode(checked)
        if checked:
            self.notify.emit("标点模式：在平面图上点一下，按点位表顺序摆放未布点")

    def _on_map_clicked(self, x_norm: float, y_norm: float) -> None:
        if self._map_id is None:
            show_error(self, "地图布点", "请先导入平面图")
            return
        pending = next(
            (
                row
                for row in self._map_points
                if int(row["point_id"]) not in self._map_markers
            ),
            None,
        )
        if pending is None:
            show_info(self, "地图布点", "该楼层点位已全部布完；可拖动标记调整位置")
            self.map_place_btn.setChecked(False)
            return
        try:
            marker_id = self.context.map_service.place_marker(
                self._map_id, int(pending["point_id"]), x_norm, y_norm
            )
        except Exception as exc:  # noqa: BLE001
            show_error(self, "地图布点", exc)
            return
        self._store_marker(pending, marker_id, x_norm, y_norm)
        self.notify.emit(f"已布点：{pending['point_name']}")

    def _store_marker(self, row, marker_id: int, x_norm: float, y_norm: float) -> None:
        """本地点位缓存 + 重绘（不重新读图，避免大图反复解码）。"""
        point_id = int(row["point_id"])
        self._map_markers[point_id] = {
            "marker_id": int(marker_id),
            "point_id": point_id,
            "x_norm": float(x_norm),
            "y_norm": float(y_norm),
            "gps_anchor": 0,
        }
        self._draw_markers()
        self._fill_marker_table()
        for index, item in enumerate(self._map_points):
            if int(item["point_id"]) == point_id:
                self.marker_table.selectRow(index)
                break
        self._update_map_progress()
        self._update_map_buttons()
        self.refresh_points()

    def _on_marker_clicked(self, marker_id: int) -> None:
        for row_index in range(self.marker_table.rowCount()):
            item = self.marker_table.item(row_index, 0)
            point_id = item.data(Qt.UserRole) if item is not None else None
            marker = self._map_markers.get(int(point_id)) if point_id is not None else None
            if marker is not None and int(marker["marker_id"]) == int(marker_id):
                self._map_selected_marker = int(marker_id)
                self.marker_table.selectRow(row_index)
                break
        self._update_map_buttons()

    def _on_marker_moved(self, marker_id: int, x_norm: float, y_norm: float) -> None:
        try:
            self.context.map_service.move_marker(marker_id, x_norm, y_norm)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "移动标记", exc)
            self._load_floor_map()
            return
        for marker in self._map_markers.values():
            if int(marker["marker_id"]) == int(marker_id):
                marker["x_norm"] = float(x_norm)
                marker["y_norm"] = float(y_norm)
                break
        self._update_calibration_label()
        self.notify.emit("点位标记位置已更新")

    def _on_marker_row_changed(self) -> None:
        self._update_map_buttons()

    def _locate_marker(self) -> None:
        marker = self._marker_for_row(self.marker_table.currentRow())
        if marker is None:
            show_info(self, "定位标记", "该点位还没有布点：打开「标点模式」在图上点一下即可")
            return
        self.map_canvas.center_on_marker(int(marker["marker_id"]))

    def _locate_marker_row(self, item: QTableWidgetItem) -> None:
        marker = self._marker_for_row(item.row())
        if marker is None:
            show_info(self, "定位标记", "该点位还没有布点：打开「标点模式」在图上点一下即可")
            return
        self.map_canvas.center_on_marker(int(marker["marker_id"]))

    def _remove_marker(self) -> None:
        marker = self._marker_for_row(self.marker_table.currentRow())
        if marker is None:
            show_info(self, "删除标记", "该点位还没有布点")
            return
        row = self._map_points[self.marker_table.currentRow()]
        if not confirm(
            self,
            "删除标记",
            f"确定从图上删除「{row['point_name']}」的标记？\n（采样点本身不受影响）",
            danger=True,
        ):
            return
        try:
            self.context.map_service.remove_marker(int(marker["marker_id"]))
        except Exception as exc:  # noqa: BLE001
            show_error(self, "删除标记", exc)
            return
        target = int(marker["marker_id"])
        self._map_markers = {
            point_id: item
            for point_id, item in self._map_markers.items()
            if int(item["marker_id"]) != target
        }
        self._draw_markers()
        self._fill_marker_table()
        self._update_map_progress()
        self._update_map_buttons()
        self._update_calibration_label()
        self.refresh_points()
        self.notify.emit("点位标记已删除")

    # ------------------------------------------------------------------
    # 楼层表格
    # ------------------------------------------------------------------
    def _checked_floors(self) -> list[Floor]:
        by_name = {floor.name: floor for floor in self._plan.floors}
        floors = [by_name[name] for name in self._checked if name in by_name]
        return sorted(floors)

    def _fill_floor_table(self) -> None:
        stats = {}
        if self._project_id is not None:
            try:
                stats = {
                    str(item["floor"]): item
                    for item in self.context.point_service.floor_stats(self._project_id)
                }
            except Exception:  # noqa: BLE001 - 仅展示用
                stats = {}
        self._filling = True
        self.floor_table.setRowCount(len(self._plan.floors))
        for row_index, floor in enumerate(self._plan.floors):
            check_item = QTableWidgetItem()
            check_item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            check_item.setCheckState(Qt.Checked if floor.name in self._checked else Qt.Unchecked)
            check_item.setData(Qt.UserRole, floor.name)
            self.floor_table.setItem(row_index, 0, check_item)
            self.floor_table.setItem(row_index, 1, QTableWidgetItem(floor.name))
            self.floor_table.setItem(row_index, 2, QTableWidgetItem(floor.kind_label))
            self.floor_table.setItem(row_index, 3, QTableWidgetItem(self._plan.mark_label(floor)))
            stat = stats.get(floor.name, {})
            text = f"{stat.get('total', 0)} 个 / 完成 {stat.get('done', 0)}" if stat else "—"
            self.floor_table.setItem(row_index, 4, QTableWidgetItem(text))
        self._filling = False
        self.rule_label.setText(self._plan.rule_text())

    def _on_floor_item_changed(self, item: QTableWidgetItem) -> None:
        if self._filling or item.column() != 0:
            return
        name = str(item.data(Qt.UserRole) or "")
        try:
            floor = Floor.parse(name)
        except ValueError:
            return
        required = self._plan.is_required(floor)
        checked = item.checkState() == Qt.Checked
        if required and not checked:
            self._filling = True
            item.setCheckState(Qt.Checked)
            self._filling = False
            show_info(self, "楼层配置", f"{name} 是{self._plan.mark_label(floor)}层，不能取消勾选")
            return
        if checked:
            self._checked.add(name)
        else:
            self._checked.discard(name)
        self._update_preview()

    # ------------------------------------------------------------------
    # 楼层操作
    # ------------------------------------------------------------------
    def _generate_floors(self) -> None:
        try:
            plan = FloorPlan.from_counts(
                self.basement_spin.value(),
                self.above_spin.value(),
                int(self.interval_combo.currentData() or DEFAULT_INTERVAL),
            )
        except ValueError as exc:
            show_error(self, "楼层配置", exc)
            return
        self._plan = plan
        self._checked = {floor.name for floor in plan.selected}
        self._fill_floor_table()
        self._update_preview()
        self.notify.emit(f"已生成 {len(plan.floors)} 层，按规范推荐 {len(self._checked)} 层")

    def _add_floor(self) -> None:
        name = self.floor_edit.text().strip()
        if not name:
            return
        try:
            floor = self._plan.add(name)
        except ValueError as exc:
            show_error(self, "添加楼层", exc)
            return
        self._checked.add(floor.name)
        self.floor_edit.clear()
        self._fill_floor_table()
        self._update_preview()

    def _remove_floor(self) -> None:
        row = self.floor_table.currentRow()
        if row < 0:
            show_error(self, "删除楼层", "请先在楼层表格中选中一行")
            return
        item = self.floor_table.item(row, 1)
        name = item.text() if item is not None else ""
        if not confirm(self, "删除楼层", f"确定从楼层清单中移除 {name}？\n（不会删除数据库里已有点位）"):
            return
        try:
            floor = self._plan.remove(name)
        except ValueError as exc:
            show_error(self, "删除楼层", exc)
            return
        self._checked.discard(floor.name)
        self._fill_floor_table()
        self._update_preview()

    def _apply_rule(self) -> None:
        self._checked = {floor.name for floor in self._plan.selected}
        self._fill_floor_table()
        self._update_preview()

    def _on_interval_changed(self, _index: int = -1) -> None:
        self._plan.interval = int(self.interval_combo.currentData() or DEFAULT_INTERVAL)
        self._checked = {floor.name for floor in self._plan.selected}
        self._fill_floor_table()
        self._update_preview()

    def _load_floors_from_project(self, silent: bool = False) -> None:
        if self._project_id is None:
            if not silent:
                show_error(self, "从工程加载", "请先在顶部选择工程")
            return
        try:
            stats = self.context.point_service.floor_stats(self._project_id)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "从工程加载", exc)
            return
        names = [str(item["floor"]) for item in stats if item["floor"]]
        if not names:
            if not silent:
                show_info(self, "从工程加载", "该工程还没有点位，请先批量初始化")
            self._fill_floor_table()
            self._fill_points_floor_filter()
            self._update_preview()
            return
        merged = set(self._plan.names()) | set(names)
        try:
            self._plan = FloorPlan.from_names(merged, interval=self._plan.interval)
        except ValueError as exc:
            show_error(self, "从工程加载", exc)
            return
        self._checked |= set(names)
        self._fill_floor_table()
        self._fill_points_floor_filter()
        self._update_preview()

    # ------------------------------------------------------------------
    # 初始化预览 / 执行
    # ------------------------------------------------------------------
    def _update_preview(self) -> None:
        checked = self._checked_floors()
        names = [floor.name for floor in checked]
        if self._project_id is None:
            self.preview_label.setText("请先在顶部选择工程")
            self.init_btn.setEnabled(False)
            return
        if not names:
            self.preview_label.setText("请至少勾选一个楼层")
            self.init_btn.setEnabled(False)
            return
        try:
            total, existing = self.context.point_service.preview(
                self._project_id, names, self._templates
            )
        except ValueError as exc:
            self.preview_label.setText(f"点位模板有误：{exc}")
            self.init_btn.setEnabled(False)
            return
        self.preview_label.setText(
            f"已选 {len(names)} 层（{', '.join(names)}）· 每层 {len(self._templates.templates)} 个点位"
            f" → 将写入 {total} 条，其中 {existing} 条已存在会自动跳过"
        )
        self.init_btn.setEnabled(True)

    def _initialize_points(self) -> None:
        if self._project_id is None:
            return
        names = [floor.name for floor in self._checked_floors()]
        if not names:
            show_error(self, "批量初始化", "请至少勾选一个楼层")
            return
        try:
            total, existing = self.context.point_service.preview(
                self._project_id, names, self._templates
            )
        except ValueError as exc:
            show_error(self, "批量初始化", exc)
            return
        if not confirm(
            self,
            "批量初始化点位",
            f"将向工程写入 {len(names)} 层 × {len(self._templates.templates)} 个点位，"
            f"共 {total} 条记录（{existing} 条已存在会跳过）。\n确定继续？",
        ):
            return
        try:
            result = self.context.point_service.initialize(
                self._project_id, names, self._templates
            )
        except DuplicateRecordError as exc:
            show_error(self, "批量初始化", f"点位重复：{exc}")
            return
        except Exception as exc:  # noqa: BLE001 - 服务层异常直接展示
            show_error(self, "批量初始化", exc)
            return
        self.result_label.setText(result.summary())
        self.notify.emit(result.summary())
        self._fill_floor_table()
        self._fill_points_floor_filter()
        self.refresh_points()
        self._update_preview()

    # ------------------------------------------------------------------
    # 点位模板操作
    # ------------------------------------------------------------------
    def _fill_template_table(self) -> None:
        self.tpl_table.setRowCount(len(self._templates.templates))
        for row_index, item in enumerate(self._templates.templates):
            self.tpl_table.setItem(row_index, 0, QTableWidgetItem(item.name))
            self.tpl_table.setItem(
                row_index, 1, QTableWidgetItem(label_of(POINT_TYPE, item.point_type))
            )
            self.tpl_table.setItem(row_index, 2, QTableWidgetItem(item.location_desc or "—"))
            self.tpl_table.setItem(row_index, 3, QTableWidgetItem("自定义" if item.custom else "固定"))

    def _template_index(self) -> int | None:
        row = self.tpl_table.currentRow()
        if row < 0 or row >= len(self._templates.templates):
            show_error(self, "点位模板", "请先在模板表格中选中一行")
            return None
        return row

    def _rename_template(self) -> None:
        index = self._template_index()
        if index is None:
            return
        current = self._templates.templates[index].name
        name, ok = QInputDialog.getText(self, "重命名点位", "新点位名称：", text=current)
        if not ok:
            return
        try:
            self._templates.rename(index, name)
        except ValueError as exc:
            show_error(self, "重命名点位", exc)
            return
        self._fill_template_table()
        self._update_preview()

    def _add_template(self) -> None:
        name, ok = QInputDialog.getText(self, "新增点位", "点位名称（如 会议室）：")
        if not ok or not name.strip():
            return
        labels = list(POINT_TYPE.values())
        label, type_ok = QInputDialog.getItem(
            self, "新增点位", "点位类型：", labels, 5, False
        )
        point_type = list(POINT_TYPE)[labels.index(label)] if type_ok else "other"
        try:
            self._templates.add(name.strip(), point_type)
        except ValueError as exc:
            show_error(self, "新增点位", exc)
            return
        self._fill_template_table()
        self._update_preview()

    def _remove_template(self) -> None:
        index = self._template_index()
        if index is None:
            return
        name = self._templates.templates[index].name
        if not confirm(self, "删除点位模板", f"确定删除模板点位「{name}」？\n（已写入数据库的点位不受影响）"):
            return
        try:
            self._templates.remove(index)
        except ValueError as exc:
            show_error(self, "删除点位模板", exc)
            return
        self._fill_template_table()
        self._update_preview()

    def _reset_templates(self) -> None:
        if not confirm(self, "恢复默认模板", "将恢复为 9 个固定点位 + 3 个自定义点位，当前改动会丢失。继续？"):
            return
        self._templates.reset()
        self._fill_template_table()
        self._update_preview()

    # ------------------------------------------------------------------
    # 已配置点位
    # ------------------------------------------------------------------
    def _fill_points_floor_filter(self) -> None:
        current = self.point_floor_combo.currentData()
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
        self.point_floor_combo.blockSignals(True)
        self.point_floor_combo.clear()
        self.point_floor_combo.addItem("全部楼层", None)
        for floor in floors:
            self.point_floor_combo.addItem(floor, floor)
        index = self.point_floor_combo.findData(current)
        self.point_floor_combo.setCurrentIndex(index if index >= 0 else 0)
        self.point_floor_combo.blockSignals(False)

    def refresh_points(self, _index: int = -1) -> None:
        self._points = {}
        self.point_table.setRowCount(0)
        if self._project_id is None:
            return
        floor = self.point_floor_combo.currentData()
        try:
            rows = self.context.point_service.list_points(self._project_id, floor)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "点位列表", exc)
            return
        self._points = {int(row["point_id"]): row for row in rows}
        try:
            markers = self.context.map_service.marker_points(self._project_id)
        except Exception:  # noqa: BLE001 - 「地图」列仅展示用
            markers = {}
        self.point_table.setRowCount(len(self._points))
        for row_index, (point_id, row) in enumerate(self._points.items()):
            marker = markers.get(point_id)
            values = [
                str(row["floor"]),
                str(row["point_name"]),
                label_of(POINT_TYPE, row["point_type"], str(row["point_type"])),
                label_of(POINT_STATUS, row["test_status"], str(row["test_status"])),
                "已布点" if marker is not None else "未布点",
                format_coord(row["gnss_latitude"], row["gnss_longitude"]),
                str(row["location_desc"] or "—"),
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if column == 0:
                    item.setData(Qt.UserRole, point_id)
                if column == 3:
                    item.setForeground(QColor(_STATUS_COLORS.get(str(row["test_status"]), "#334155")))
                if column == 4:
                    item.setForeground(QColor("#15803d" if marker is not None else "#b91c1c"))
                if column == 5:
                    self._decorate_gps_item(item, row)
                self.point_table.setItem(row_index, column, item)
        self._fill_floor_table()

    def _decorate_gps_item(self, item: QTableWidgetItem, row: sqlite3.Row) -> None:
        """GPS 坐标列：有定位显示青色 + 采样时间/卫星数/精度，没定位显示灰色并说明原因。"""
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
        sample_time = row["gnss_sample_time"] if "gnss_sample_time" in keys else None
        if sample_time:
            parts.append(f"采样时间 {sample_time}")
        satellites = row["gnss_satellite_count"] if "gnss_satellite_count" in keys else None
        if satellites:
            parts.append(f"卫星 {satellites} 颗")
        accuracy = row["gnss_accuracy"] if "gnss_accuracy" in keys else None
        if accuracy is not None:
            parts.append(f"水平精度 {float(accuracy):g} m")
        item.setToolTip(" · ".join(parts) or "已记录 GPS 坐标")

    def _current_point(self) -> tuple[int, sqlite3.Row] | None:
        row_index = self.point_table.currentRow()
        if row_index < 0:
            return None
        item = self.point_table.item(row_index, 0)
        if item is None:
            return None
        point_id = item.data(Qt.UserRole)
        if point_id is None:
            return None
        row = self._points.get(int(point_id))
        return (int(point_id), row) if row is not None else None

    # ------------------------------------------------------------------
    # 点位增删改
    # ------------------------------------------------------------------
    def _add_point(self) -> None:
        if self._project_id is None:
            show_error(self, "新增点位", "请先选择工程")
            return
        floors = [floor.name for floor in self._plan.floors]
        dialog = PointDialog(floors, self.point_floor_combo.currentData() or "", self)
        if dialog.exec_() != QDialog.Accepted:
            return
        floor, name, point_type, desc = dialog.values()
        try:
            self.context.point_service.add_point(self._project_id, floor, name, point_type, desc)
        except DuplicateRecordError as exc:
            show_error(self, "新增点位", f"同楼层已存在同名点位：{exc}")
            return
        except Exception as exc:  # noqa: BLE001
            show_error(self, "新增点位", exc)
            return
        self._checked.add(floor)
        self._fill_points_floor_filter()
        self.refresh_points()
        self._update_preview()
        self.notify.emit(f"已新增点位：{floor} {name}")

    def _rename_point(self) -> None:
        current = self._current_point()
        if current is None:
            show_error(self, "重命名点位", "请先在下方点位表中选中一行")
            return
        point_id, row = current
        name, ok = QInputDialog.getText(
            self, "重命名点位", "新点位名称：", text=str(row["point_name"])
        )
        if not ok:
            return
        try:
            self.context.point_service.rename_point(point_id, name)
        except DuplicateRecordError as exc:
            show_error(self, "重命名点位", f"同楼层已存在同名点位：{exc}")
            return
        except Exception as exc:  # noqa: BLE001
            show_error(self, "重命名点位", exc)
            return
        self.refresh_points()
        self._update_preview()
        self.notify.emit(f"点位已重命名为：{name.strip()}")

    def _delete_point(self) -> None:
        current = self._current_point()
        if current is None:
            show_error(self, "删除点位", "请先在下方点位表中选中一行")
            return
        point_id, row = current
        if not confirm(
            self,
            "删除点位",
            f"确定删除点位「{row['floor']} {row['point_name']}」？\n"
            "该点位的射频/性能/拨测数据会一并删除，且不可恢复。",
            danger=True,
        ):
            return
        try:
            self.context.point_service.delete_point(point_id)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "删除点位", exc)
            return
        self._fill_points_floor_filter()
        self.refresh_points()
        self._update_preview()
        self.notify.emit(f"点位已删除：{row['floor']} {row['point_name']}")

    def stop(self) -> None:
        self.runner.wait(3000)







