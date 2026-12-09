"""离线地理图页：登记地理源，并把会话轨迹投影叠加到底图上（schema v5）。

所有坐标转换与归一化在 ``GeoSourceService`` 内完成；页面只负责选择
底图/会话和绘制，不直接读 SQL，也不自行做 GCJ-02 / BD-09 换算。

English: the canvas consumes normalized 0..1 points only. Adding a new basemap
type should extend the service, not introduce coordinate math in this widget.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PyQt5.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QImage, QPainter, QPen
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from db.models import GEO_SOURCE_KIND, label_of
from gui.context import AppContext
from gui.widgets import (
    Card,
    ResponsiveSplitter,
    confirm,
    make_button,
    set_table_columns,
    show_error,
)
from services.geo_source_service import GeoSourceService, ProjectedTrace

_SOURCE_COLUMNS = (
    ("名称", 140),
    ("坐标系", 86),
    ("文件", 220),
    ("范围", 240),
    ("备注", 150),
)


def _path_text(path: Path | None) -> str:
    return "—" if path is None else str(path)


class GeoMapCanvas(QWidget):
    """图片底图 + 归一化轨迹路径（纯展示控件）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(420, 320)
        self._image: QImage | None = None
        self._points: list[dict[str, Any]] = []
        self._bounds: dict[str, float] | None = None

    @property
    def point_count(self) -> int:
        return len(self._points)

    @property
    def has_image(self) -> bool:
        return self._image is not None and not self._image.isNull()

    def set_content(
        self,
        image: QImage | None,
        points: list[dict[str, Any]],
        bounds: dict[str, float] | None,
    ) -> None:
        self._image = image
        self._points = list(points)
        self._bounds = dict(bounds) if bounds else None
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#f8fafc"))
        area = QRectF(self.rect()).adjusted(10, 10, -10, -26)
        target = self._fit_rect(area)
        painter.fillRect(target, QColor("#ffffff"))
        if self._image is not None and not self._image.isNull():
            painter.drawImage(target, self._image)
        else:
            self._draw_grid(painter, target)
        if self._points:
            self._draw_path(painter, target)
        painter.setPen(QColor("#64748b"))
        painter.setFont(QFont("Microsoft YaHei UI", 9))
        if self._bounds:
            text = (
                f"{self._bounds['min_lat']:.6f}, {self._bounds['min_lon']:.6f} ~ "
                f"{self._bounds['max_lat']:.6f}, {self._bounds['max_lon']:.6f}"
            )
        else:
            text = "无地理范围"
        painter.drawText(
            QRectF(10, self.height() - 22, self.width() - 20, 18),
            Qt.AlignLeft | Qt.AlignVCenter,
            f"轨迹点 {len(self._points)} · 范围 {text}",
        )

    def _fit_rect(self, area: QRectF) -> QRectF:
        if self._image is None or self._image.isNull():
            return area
        image_w = max(1, self._image.width())
        image_h = max(1, self._image.height())
        scale = min(area.width() / image_w, area.height() / image_h)
        width = image_w * scale
        height = image_h * scale
        return QRectF(
            area.left() + (area.width() - width) / 2,
            area.top() + (area.height() - height) / 2,
            width,
            height,
        )

    @staticmethod
    def _draw_grid(painter: QPainter, area: QRectF) -> None:
        painter.setPen(QPen(QColor("#e2e8f0"), 1.0))
        for index in range(1, 10):
            x = area.left() + area.width() * index / 10
            y = area.top() + area.height() * index / 10
            painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
        painter.setPen(QColor("#94a3b8"))
        painter.setFont(QFont("Microsoft YaHei UI", 9))
        painter.drawText(area, Qt.AlignCenter, "未加载离线底图（仍可按轨迹自适应显示）")

    def _draw_path(self, painter: QPainter, area: QRectF) -> None:
        positions = [
            QPointF(
                area.left() + float(point["x_norm"]) * area.width(),
                area.top() + float(point["y_norm"]) * area.height(),
            )
            for point in self._points
        ]
        painter.setPen(QPen(QColor("#2563eb"), 2.0))
        for start, end in zip(positions, positions[1:]):
            painter.drawLine(start, end)
        if positions:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#16a34a"))
            painter.drawEllipse(positions[0], 4.0, 4.0)
            painter.setBrush(QColor("#dc2626"))
            painter.drawEllipse(positions[-1], 4.0, 4.0)
        for point, position in zip(self._points, positions):
            rsrp = point.get("rsrp")
            if rsrp is None:
                color = QColor("#64748b")
            elif float(rsrp) >= -95:
                color = QColor("#16a34a")
            elif float(rsrp) >= -105:
                color = QColor("#d97706")
            else:
                color = QColor("#dc2626")
            painter.setBrush(color)
            painter.setPen(QPen(QColor("#ffffff"), 1.0))
            painter.drawEllipse(position, 3.0, 3.0)
class GeoMapPage(QWidget):
    """离线地理源管理 + 会话轨迹上图。"""

    notify = pyqtSignal(str)
    project_changed = pyqtSignal(int)

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.service = GeoSourceService(context.db)
        self._project_id: int | None = None
        self._geo_id: int | None = None
        self._sources: list[Any] = []
        self._preferred_project_id: int | None = None
        self._loading = False
        self._build_ui()
        self.reload_projects()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("离线地理图")
        title.setObjectName("sectionTitle")
        subtitle = QLabel("登记 WGS84 / GCJ-02 / BD-09 / 图片底图，按会话把逐样本轨迹投影到底图上")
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
        header.addWidget(QLabel("会话"))
        self.session_combo = QComboBox()
        self.session_combo.setMinimumWidth(260)
        self.session_combo.currentIndexChanged.connect(lambda _index: self.refresh_map())
        header.addWidget(self.session_combo)
        self.refresh_btn = make_button("刷新", primary=True)
        self.refresh_btn.clicked.connect(self.refresh)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        self.splitter = ResponsiveSplitter(Qt.Horizontal, narrow_below=1200)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_source_panel())
        self.splitter.addWidget(self._build_map_card())
        self.splitter.setSizes([560, 760])
        settings = self.context.settings
        sizes = settings.splitter_sizes("geo_map") if settings is not None else []
        if len(sizes) == 2:
            self.splitter.setSizes(sizes)
        self.splitter.splitterMoved.connect(self._save_splitter)
        root.addWidget(self.splitter, 1)
        self._set_form_enabled(False)

    def _build_source_panel(self) -> QWidget:
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self._build_source_list_card(), 1)
        layout.addWidget(self._build_source_form_card())
        return host

    def _build_source_list_card(self) -> Card:
        card = Card("离线地理源", "选中一行加载到底图；同名地理源再次保存会覆盖元数据")
        self.source_table = QTableWidget(0, len(_SOURCE_COLUMNS))
        self.source_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.source_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.source_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.source_table.setAlternatingRowColors(True)
        self.source_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.source_table,
            [name for name, _width in _SOURCE_COLUMNS],
            [width for _name, width in _SOURCE_COLUMNS],
        )
        self.source_table.itemSelectionChanged.connect(self._on_source_selected)
        card.add(self.source_table)
        self.source_info = QLabel("请选择工程")
        self.source_info.setObjectName("cardHint")
        self.source_info.setWordWrap(True)
        card.add(self.source_info)
        return card

    def _build_source_form_card(self) -> Card:
        card = Card("地理源登记", "bounds 为 min_lat,min_lon,max_lat,max_lon；留空则按轨迹自适应")
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(QLabel("名称"))
        self.name_edit = QLineEdit()
        self.name_edit.setMinimumWidth(140)
        row1.addWidget(self.name_edit, 1)
        row1.addWidget(QLabel("坐标系"))
        self.kind_combo = QComboBox()
        for code, label in GEO_SOURCE_KIND.items():
            self.kind_combo.addItem(label, code)
        row1.addWidget(self.kind_combo)
        card.add_layout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(QLabel("文件"))
        self.file_edit = QLineEdit()
        self.file_edit.setPlaceholderText("本地图片路径（可选）")
        row2.addWidget(self.file_edit, 1)
        self.browse_btn = make_button("浏览…")
        self.browse_btn.clicked.connect(self._browse_file)
        row2.addWidget(self.browse_btn)
        card.add_layout(row2)

        row3 = QHBoxLayout()
        row3.setSpacing(8)
        row3.addWidget(QLabel("范围"))
        self.bounds_edit = QLineEdit()
        self.bounds_edit.setPlaceholderText("min_lat,min_lon,max_lat,max_lon（可空）")
        row3.addWidget(self.bounds_edit, 1)
        row3.addWidget(QLabel("备注"))
        self.remark_edit = QLineEdit()
        row3.addWidget(self.remark_edit, 1)
        card.add_layout(row3)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.new_btn = make_button("新建地理源")
        self.new_btn.clicked.connect(self._new_source)
        self.save_btn = make_button("保存地理源", primary=True)
        self.save_btn.clicked.connect(self._save_source)
        self.delete_btn = make_button("删除", danger=True)
        self.delete_btn.clicked.connect(self._delete_source)
        for widget in (self.new_btn, self.save_btn, self.delete_btn):
            buttons.addWidget(widget)
        buttons.addStretch(1)
        card.add_layout(buttons)
        self.form_info = QLabel("请选择地理源或新建")
        self.form_info.setObjectName("cardHint")
        self.form_info.setWordWrap(True)
        card.add(self.form_info)
        return card

    def _build_map_card(self) -> Card:
        card = Card("轨迹上图", "轨迹按会话读取并按底图范围归一化；未加载底图时按轨迹自适应显示")
        self.map_canvas = GeoMapCanvas()
        card.add(self.map_canvas)
        self.map_info = QLabel("请选择工程")
        self.map_info.setObjectName("cardHint")
        self.map_info.setWordWrap(True)
        card.add(self.map_info)
        return card

    def _save_splitter(self, *_args: object) -> None:
        settings = self.context.settings
        if settings is not None:
            settings.save_splitter("geo_map", self.splitter.sizes())

    # ------------------------------------------------------------------
    # 工程 / 地理源
    # ------------------------------------------------------------------
    def reload_projects(self) -> None:
        previous = self._project_id or self._preferred_project_id
        self._preferred_project_id = None
        try:
            rows = self.context.project_service.list_projects()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "离线地理图", exc)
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
        self._geo_id = None
        self.refresh_sources()
        self._fill_sessions()
        self.refresh_map()
        if self._project_id is not None:
            self.project_changed.emit(self._project_id)

    def refresh(self) -> None:
        self._preferred_project_id = self._project_id
        self.refresh_sources(select=self._geo_id)
        self._fill_sessions()
        self.refresh_map()
        self.notify.emit("地理图已刷新")

    def refresh_sources(self, select: int | None = None) -> None:
        previous = select if select is not None else self._geo_id
        self._sources = []
        if self._project_id is not None:
            try:
                self._sources = list(self.service.list_sources(self._project_id))
            except Exception as exc:  # noqa: BLE001
                show_error(self, "读取地理源", exc)
                return
        self.source_table.blockSignals(True)
        self.source_table.setRowCount(len(self._sources))
        for index, row in enumerate(self._sources):
            bounds = self.service.parse_bounds(row["bounds_json"])
            values = [
                row["source_name"],
                label_of(GEO_SOURCE_KIND, row["source_kind"], str(row["source_kind"] or "")),
                _path_text(self.service.source_image_path(row)),
                "" if bounds is None else (
                    f"{bounds['min_lat']:.6f},{bounds['min_lon']:.6f} ~ "
                    f"{bounds['max_lat']:.6f},{bounds['max_lon']:.6f}"
                ),
                row["remark"] or "",
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                if column == 1:
                    item.setForeground(QColor("#0f766e"))
                self.source_table.setItem(index, column, item)
        self.source_table.blockSignals(False)
        self.source_info.setText(
            "请选择工程" if self._project_id is None else f"共 {len(self._sources)} 个地理源"
        )
        target = previous
        if target is None and self._sources:
            target = int(self._sources[0]["geo_id"])
        if target is not None:
            for index, row in enumerate(self._sources):
                if int(row["geo_id"]) == int(target):
                    self.source_table.selectRow(index)
                    return
        self._clear_form()
        self.map_canvas.set_content(None, [], None)

    def _on_source_selected(self) -> None:
        if self._loading:
            return
        row = self.source_table.currentRow()
        if row < 0 or row >= len(self._sources):
            return
        source = self._sources[row]
        self._geo_id = int(source["geo_id"])
        self._loading = True
        try:
            self.name_edit.setText(str(source["source_name"] or ""))
            index = self.kind_combo.findData(source["source_kind"])
            self.kind_combo.setCurrentIndex(index if index >= 0 else 0)
            self.file_edit.setText(str(source["file_path"] or ""))
            bounds = self.service.parse_bounds(source["bounds_json"])
            self.bounds_edit.setText(
                "" if bounds is None else (
                    f"{bounds['min_lat']},{bounds['min_lon']},"
                    f"{bounds['max_lat']},{bounds['max_lon']}"
                )
            )
            self.remark_edit.setText(str(source["remark"] or ""))
        finally:
            self._loading = False
        self._set_form_enabled(True)
        self.delete_btn.setEnabled(True)
        self.form_info.setText(f"正在查看：{source['source_name']}（geo_id={self._geo_id}）")
        self.refresh_map()

    # ------------------------------------------------------------------
    # 表单操作
    # ------------------------------------------------------------------
    def _set_form_enabled(self, enabled: bool) -> None:
        for widget in (
            self.name_edit,
            self.kind_combo,
            self.file_edit,
            self.browse_btn,
            self.bounds_edit,
            self.remark_edit,
            self.new_btn,
            self.save_btn,
        ):
            widget.setEnabled(enabled)
        if not enabled:
            self.delete_btn.setEnabled(False)

    def _clear_form(self) -> None:
        self._loading = True
        try:
            self.name_edit.clear()
            self.kind_combo.setCurrentIndex(0)
            self.file_edit.clear()
            self.bounds_edit.clear()
            self.remark_edit.clear()
        finally:
            self._loading = False
        self._geo_id = None
        self.form_info.setText("请选择地理源或新建")
        self._set_form_enabled(self._project_id is not None)
        self.delete_btn.setEnabled(False)

    def _new_source(self) -> None:
        self.source_table.clearSelection()
        self._clear_form()
        self._set_form_enabled(self._project_id is not None)
        self.form_info.setText("新建地理源：填写名称与坐标系后保存")
        self.name_edit.setFocus()

    def _collect_form(self) -> dict[str, Any]:
        return {
            "source_name": self.name_edit.text().strip(),
            "source_kind": self.kind_combo.currentData(),
            "file_path": self.file_edit.text().strip(),
            "bounds": self.bounds_edit.text().strip(),
            "remark": self.remark_edit.text().strip(),
        }

    def _save_source(self) -> None:
        if self._project_id is None:
            show_error(self, "保存地理源", "请先选择工程")
            return
        try:
            geo_id = self.service.save_source(
                self._project_id,
                self._collect_form(),
                geo_id=self._geo_id,
            )
        except Exception as exc:  # noqa: BLE001
            show_error(self, "保存地理源", exc)
            return
        self.refresh_sources(select=geo_id)
        self._geo_id = geo_id
        self.refresh_map()
        self.notify.emit(f"地理源已保存：geo_id={geo_id}")

    def _delete_source(self) -> None:
        if self._geo_id is None:
            return
        if not confirm(self, "删除地理源", "只会删除登记信息，不会删除本地图片文件。是否继续？"):
            return
        geo_id = self._geo_id
        try:
            self.service.delete_source(geo_id)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "删除地理源", exc)
            return
        self._geo_id = None
        self.refresh_sources()
        self.refresh_map()
        self.notify.emit(f"地理源已删除：geo_id={geo_id}")

    def _browse_file(self) -> None:
        path_text, _filter = QFileDialog.getOpenFileName(
            self,
            "选择离线底图",
            self.file_edit.text().strip(),
            "图片 (*.png *.jpg *.jpeg *.bmp *.tif *.tiff);;所有文件 (*.*)",
        )
        if path_text:
            self.file_edit.setText(path_text)

    # ------------------------------------------------------------------
    # 会话 / 地图
    # ------------------------------------------------------------------
    def _fill_sessions(self) -> None:
        current = self.session_combo.currentData()
        self.session_combo.blockSignals(True)
        self.session_combo.clear()
        self.session_combo.addItem("全部会话", None)
        if self._project_id is not None and self.context.trace_service is not None:
            try:
                rows = self.context.trace_service.session_summaries(self._project_id)
            except Exception:  # noqa: BLE001
                rows = []
            for row in rows:
                self.session_combo.addItem(
                    f"#{row['session_id']} {row['session_name'] or '未命名'}"
                    f"（{int(row['trace_count'] or 0)} 条）",
                    int(row["session_id"]),
                )
        index = self.session_combo.findData(current) if current is not None else 0
        self.session_combo.setCurrentIndex(index if index >= 0 else 0)
        self.session_combo.blockSignals(False)

    def _current_source(self) -> Any | None:
        for row in self._sources:
            if self._geo_id is not None and int(row["geo_id"]) == int(self._geo_id):
                return row
        return None

    def refresh_map(self) -> None:
        if self._project_id is None:
            self.map_canvas.set_content(None, [], None)
            self.map_info.setText("请选择工程")
            return
        source = self._current_source()
        image: QImage | None = None
        kind = "wgs84"
        bounds = None
        hint = "未选择地理源：按轨迹自动范围显示"
        if source is not None:
            kind = str(source["source_kind"] or "wgs84")
            bounds = self.service.parse_bounds(source["bounds_json"])
            path = self.service.source_image_path(source)
            if path is not None:
                if path.is_file():
                    loaded = QImage(str(path))
                    if loaded.isNull():
                        hint = f"底图无法解码：{path}"
                    else:
                        image = loaded
                        hint = f"底图：{path.name}（{loaded.width()}×{loaded.height()}）"
                else:
                    hint = f"底图文件不存在：{path}"
            else:
                hint = "该地理源没有本地图片，仅显示轨迹"
        session_id = self.session_combo.currentData()
        try:
            rows = self.service.trace_rows(
                self._project_id,
                session_id=int(session_id) if session_id is not None else None,
            )
            projected: ProjectedTrace = self.service.project_points(rows, kind, bounds)
        except Exception as exc:  # noqa: BLE001
            self.map_canvas.set_content(image, [], None)
            self.map_info.setText(f"轨迹投影失败：{exc}")
            return
        self.map_canvas.set_content(image, projected.points, projected.bounds)
        scope = "全部会话" if session_id is None else f"会话 #{session_id}"
        extra = f"；超出范围跳过 {projected.skipped} 条" if projected.skipped else ""
        self.map_info.setText(f"{scope} · 轨迹点 {len(projected.points)} 条{extra}\n{hint}")

    def stop(self) -> None:
        """与其他页面保持一致的关闭接口（本页无后台任务）。"""
        return None

