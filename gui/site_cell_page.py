"""基站工参 / 工参邻区管理页（schema v5）。

页面只通过 ``SiteCellService`` 读写：左侧选小区，右侧编辑工参和邻区。
邻区表整组保存，空表保存即清空该小区邻区。

English: PCI/CI and coordinate validation intentionally live in the service,
not here, so imports and future APIs enforce the same rules.
"""

from __future__ import annotations

from typing import Any

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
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
from services.site_cell_service import SiteCellService

_CELL_COLUMNS = (
    ("站点", 130),
    ("小区", 130),
    ("PCI", 54),
    ("CI", 110),
    ("EARFCN", 74),
    ("频段", 54),
    ("经纬度", 176),
    ("邻区", 50),
)
_NEIGHBOR_COLUMNS = (
    ("邻区PCI", 70),
    ("邻区CI", 110),
    ("EARFCN", 84),
    ("频段", 60),
    ("RSRP", 70),
    ("备注", 150),
)


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _fmt(value: Any) -> str:
    if value is None or value == "":
        return "—"
    return f"{value:g}" if isinstance(value, float) else str(value)


class SiteCellPage(QWidget):
    """工参库与邻区关系维护（所有校验在 SiteCellService）。"""

    notify = pyqtSignal(str)
    project_changed = pyqtSignal(int)

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.service = SiteCellService(context.db)
        self._project_id: int | None = None
        self._cell_id: int | None = None
        self._cells: list[Any] = []
        self._loading = False
        self._preferred_project_id: int | None = None
        self._build_ui()
        self.reload_projects()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("基站工参与邻区")
        title.setObjectName("sectionTitle")
        subtitle = QLabel("维护基站小区工参（PCI / CI / 频点 / 坐标）与人工邻区关系，供轨迹核查与 PCI 回填")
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
        header.addWidget(QLabel("搜索"))
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("站点 / 小区 / PCI / CI")
        self.search_edit.setMinimumWidth(180)
        self.search_edit.returnPressed.connect(self.refresh_cells)
        header.addWidget(self.search_edit)
        self.refresh_btn = make_button("刷新", primary=True)
        self.refresh_btn.clicked.connect(self.refresh)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_list_card())
        self.splitter.addWidget(self._build_editor())
        self.splitter.setSizes([620, 560])
        settings = self.context.settings
        sizes = settings.splitter_sizes("site_cell") if settings is not None else []
        if len(sizes) == 2:
            self.splitter.setSizes(sizes)
        self.splitter.splitterMoved.connect(self._save_splitter)
        root.addWidget(self.splitter, 1)
        self._set_editor_enabled(False)

    def _build_list_card(self) -> Card:
        card = Card("工参列表", "选中小区后在右侧编辑；搜索支持站点/小区/PCI/CI")
        self.cell_table = QTableWidget(0, len(_CELL_COLUMNS))
        self.cell_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.cell_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.cell_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.cell_table.setAlternatingRowColors(True)
        self.cell_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.cell_table,
            [name for name, _width in _CELL_COLUMNS],
            [width for _name, width in _CELL_COLUMNS],
        )
        self.cell_table.itemSelectionChanged.connect(self._on_cell_selected)
        card.add(self.cell_table)
        self.list_info = QLabel("请选择工程")
        self.list_info.setObjectName("cardHint")
        self.list_info.setWordWrap(True)
        card.add(self.list_info)
        return card

    def _build_editor(self) -> QWidget:
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self._build_form_card())
        layout.addWidget(self._build_neighbor_card(), 1)
        return host
    def _build_form_card(self) -> Card:
        card = Card("小区工参", "PCI + CI 是小区唯一标识；重复保存会更新同一个小区的工参")
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.fields: dict[str, QLineEdit] = {}
        specs = [
            ("site_name", "站点名称", "如：A 站"),
            ("cell_name", "小区名称", "如：A-1"),
            ("pci", "PCI", "0~503"),
            ("ci", "CI", "小区标识"),
            ("enb_id", "eNB ID", "可空"),
            ("tac", "TAC", "可空"),
            ("earfcn", "EARFCN", "可空"),
            ("band", "频段", "如：B3 / B40"),
            ("bandwidth", "带宽(MHz)", "可空"),
            ("latitude", "纬度", "-90~90"),
            ("longitude", "经度", "-180~180"),
            ("address", "地址", ""),
            ("remark", "备注", ""),
        ]
        for index, (key, caption, placeholder) in enumerate(specs):
            row, column = divmod(index, 3)
            edit = QLineEdit()
            edit.setPlaceholderText(placeholder)
            self.fields[key] = edit
            grid.addWidget(QLabel(caption), row * 2, column)
            grid.addWidget(edit, row * 2 + 1, column)
        card.add_layout(grid)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.new_btn = make_button("新建小区")
        self.new_btn.clicked.connect(self._new_cell)
        self.save_btn = make_button("保存工参", primary=True)
        self.save_btn.clicked.connect(self._save_cell)
        self.delete_btn = make_button("删除小区", danger=True)
        self.delete_btn.clicked.connect(self._delete_cell)
        for widget in (self.new_btn, self.save_btn, self.delete_btn):
            buttons.addWidget(widget)
        buttons.addStretch(1)
        card.add_layout(buttons)
        self.editor_info = QLabel("请选择小区或新建")
        self.editor_info.setObjectName("cardHint")
        self.editor_info.setWordWrap(True)
        card.add(self.editor_info)
        return card

    def _build_neighbor_card(self) -> Card:
        card = Card("工参邻区", "整组保存：表格内容即该小区最终邻区；空表保存等于清空")
        self.neighbor_table = QTableWidget(0, len(_NEIGHBOR_COLUMNS))
        self.neighbor_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.neighbor_table.setAlternatingRowColors(True)
        self.neighbor_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.neighbor_table,
            [name for name, _width in _NEIGHBOR_COLUMNS],
            [width for _name, width in _NEIGHBOR_COLUMNS],
        )
        card.add(self.neighbor_table)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.add_neighbor_btn = make_button("添加邻区行")
        self.add_neighbor_btn.clicked.connect(self._add_neighbor_row)
        self.remove_neighbor_btn = make_button("删除选中行")
        self.remove_neighbor_btn.clicked.connect(self._remove_neighbor_rows)
        self.save_neighbor_btn = make_button("保存邻区", primary=True)
        self.save_neighbor_btn.clicked.connect(self._save_neighbors)
        for widget in (
            self.add_neighbor_btn,
            self.remove_neighbor_btn,
            self.save_neighbor_btn,
        ):
            buttons.addWidget(widget)
        buttons.addStretch(1)
        card.add_layout(buttons)
        self.neighbor_info = QLabel("请选择小区")
        self.neighbor_info.setObjectName("cardHint")
        self.neighbor_info.setWordWrap(True)
        card.add(self.neighbor_info)
        return card

    def _save_splitter(self, *_args: object) -> None:
        settings = self.context.settings
        if settings is not None:
            settings.save_splitter("site_cell", self.splitter.sizes())

    # ------------------------------------------------------------------
    # 工程 / 列表
    # ------------------------------------------------------------------
    def reload_projects(self) -> None:
        previous = self._project_id or self._preferred_project_id
        self._preferred_project_id = None
        try:
            rows = self.context.project_service.list_projects()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "基站工参", exc)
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
        self._cell_id = None
        self.refresh_cells()
        if self._project_id is not None:
            self.project_changed.emit(self._project_id)

    def refresh(self) -> None:
        self._preferred_project_id = self._project_id
        self.refresh_cells()
        self.notify.emit("工参列表已刷新")

    def refresh_cells(self, select: int | None = None) -> None:
        previous = select if select is not None else self._cell_id
        self._cells = []
        if self._project_id is not None:
            try:
                self._cells = list(
                    self.service.list_cells(self._project_id, self.search_edit.text())
                )
            except Exception as exc:  # noqa: BLE001
                show_error(self, "读取工参", exc)
                return
        self.cell_table.blockSignals(True)
        self.cell_table.setRowCount(len(self._cells))
        for index, row in enumerate(self._cells):
            values = [
                _text(row["site_name"]),
                _text(row["cell_name"]),
                _text(row["pci"]),
                _text(row["ci"]),
                _text(row["earfcn"]),
                _text(row["band"]),
                format_coord(row["latitude"], row["longitude"]),
                _text(row["neighbor_count"]),
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if column == 2:
                    item.setForeground(QColor("#0f766e"))
                if column == 7 and int(row["neighbor_count"] or 0):
                    item.setForeground(QColor("#1d4ed8"))
                self.cell_table.setItem(index, column, item)
        self.cell_table.blockSignals(False)
        if self._project_id is None:
            self.list_info.setText("请选择工程")
        else:
            self.list_info.setText(
                f"当前筛选 {len(self._cells)} 个小区；邻区总数 "
                f"{sum(int(row['neighbor_count'] or 0) for row in self._cells)} 条"
            )
        target = previous
        if target is None and self._cells:
            target = int(self._cells[0]["site_cell_id"])
        if target is not None:
            self._select_cell_by_id(target)
        else:
            self._clear_editor()

    def _select_cell_by_id(self, site_cell_id: int) -> None:
        for index, row in enumerate(self._cells):
            if int(row["site_cell_id"]) == int(site_cell_id):
                self.cell_table.selectRow(index)
                return
        self._clear_editor()

    def _on_cell_selected(self) -> None:
        if self._loading:
            return
        row = self.cell_table.currentRow()
        if row < 0 or row >= len(self._cells):
            return
        cell_id = int(self._cells[row]["site_cell_id"])
        if cell_id == self._cell_id:
            return
        self._cell_id = cell_id
        self._load_cell(cell_id)

    # ------------------------------------------------------------------
    # 工参表单
    # ------------------------------------------------------------------
    def _load_cell(self, site_cell_id: int) -> None:
        try:
            row = self.service.require_cell(site_cell_id)
            neighbors = self.service.list_neighbors(site_cell_id)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "读取工参", exc)
            return
        self._loading = True
        try:
            for key, edit in self.fields.items():
                edit.setText(_text(row[key]))
            self._fill_neighbors(neighbors)
        finally:
            self._loading = False
        self._set_editor_enabled(True)
        self.delete_btn.setEnabled(True)
        self.editor_info.setText(
            f"正在编辑：{row['site_name'] or '—'} / {row['cell_name'] or '—'} "
            f"（PCI {row['pci']}，CI {row['ci']}）"
        )
        self.neighbor_info.setText(f"邻区 {len(neighbors)} 条；表格内容保存后整组替换")

    def _clear_editor(self) -> None:
        self._loading = True
        try:
            for edit in self.fields.values():
                edit.clear()
            self.neighbor_table.setRowCount(0)
        finally:
            self._loading = False
        self.cell_table.clearSelection()
        self._cell_id = None
        self.editor_info.setText("请选择小区或新建")
        self.neighbor_info.setText("请选择小区")
        self._set_editor_enabled(self._project_id is not None)
        self.delete_btn.setEnabled(False)

    def _set_editor_enabled(self, enabled: bool) -> None:
        for edit in self.fields.values():
            edit.setEnabled(enabled)
        for widget in (
            self.new_btn,
            self.save_btn,
            self.add_neighbor_btn,
            self.remove_neighbor_btn,
            self.save_neighbor_btn,
        ):
            widget.setEnabled(enabled)
        if not enabled:
            self.delete_btn.setEnabled(False)
        self.neighbor_table.setEnabled(enabled)

    def _new_cell(self) -> None:
        self._clear_editor()
        self._set_editor_enabled(self._project_id is not None)
        self.save_btn.setEnabled(self._project_id is not None)
        self.editor_info.setText("新建小区：填写 PCI / CI 后保存")
        self.fields["site_name"].setFocus()

    def _collect_form(self) -> dict[str, Any]:
        return {key: edit.text().strip() for key, edit in self.fields.items()}

    def _save_cell(self) -> None:
        if self._project_id is None:
            show_error(self, "保存工参", "请先选择工程")
            return
        try:
            cell_id = self.service.save_cell(
                self._project_id,
                self._collect_form(),
                site_cell_id=self._cell_id,
            )
        except Exception as exc:  # noqa: BLE001
            show_error(self, "保存工参", exc)
            return
        self.refresh_cells(select=cell_id)
        self._cell_id = cell_id
        self._load_cell(cell_id)
        self.notify.emit(f"工参已保存：site_cell_id={cell_id}")

    def _delete_cell(self) -> None:
        if self._cell_id is None:
            return
        if not confirm(
            self,
            "删除小区",
            "删除该小区会同时删除它的工参邻区关系，是否继续？",
            danger=True,
        ):
            return
        cell_id = self._cell_id
        try:
            self.service.delete_cell(cell_id)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "删除小区", exc)
            return
        self._cell_id = None
        self.refresh_cells()
        self._clear_editor()
        self.notify.emit(f"工参小区已删除：site_cell_id={cell_id}")

    # ------------------------------------------------------------------
    # 邻区表
    # ------------------------------------------------------------------
    def _fill_neighbors(self, rows: list[Any]) -> None:
        self.neighbor_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            values = [
                _text(row["neighbor_pci"]),
                _text(row["neighbor_ci"]),
                _text(row["neighbor_earfcn"]),
                _text(row["neighbor_band"]),
                _text(row["rsrp"]),
                _text(row["remark"]),
            ]
            for column, value in enumerate(values):
                self.neighbor_table.setItem(index, column, QTableWidgetItem(value))

    def _add_neighbor_row(self) -> None:
        row = self.neighbor_table.rowCount()
        self.neighbor_table.insertRow(row)
        for column in range(self.neighbor_table.columnCount()):
            self.neighbor_table.setItem(row, column, QTableWidgetItem(""))
        self.neighbor_table.selectRow(row)
        self.neighbor_table.setCurrentCell(row, 0)
        self.neighbor_table.editItem(self.neighbor_table.item(row, 0))

    def _remove_neighbor_rows(self) -> None:
        rows = sorted(
            {index.row() for index in self.neighbor_table.selectedIndexes()},
            reverse=True,
        )
        if not rows:
            current = self.neighbor_table.currentRow()
            if current >= 0:
                rows = [current]
        for row in rows:
            self.neighbor_table.removeRow(row)

    def _collect_neighbors(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for index in range(self.neighbor_table.rowCount()):
            values: dict[str, str] = {}
            for column, key in enumerate(
                (
                    "neighbor_pci",
                    "neighbor_ci",
                    "neighbor_earfcn",
                    "neighbor_band",
                    "rsrp",
                    "remark",
                )
            ):
                item = self.neighbor_table.item(index, column)
                values[key] = item.text().strip() if item is not None else ""
            if not any(values.values()):
                continue
            rows.append(values)
        return rows

    def _save_neighbors(self) -> None:
        if self._cell_id is None:
            show_error(self, "保存邻区", "请先选择小区")
            return
        try:
            count = self.service.replace_neighbors(
                self._cell_id,
                self._collect_neighbors(),
            )
        except Exception as exc:  # noqa: BLE001
            show_error(self, "保存邻区", exc)
            return
        cell_id = self._cell_id
        self.refresh_cells(select=cell_id)
        self._load_cell(cell_id)
        self.notify.emit(f"工参邻区已保存：{count} 条")

