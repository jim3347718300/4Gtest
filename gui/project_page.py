"""工程生命周期管理页：新建 / 列表 / 打开继续 / 归档 / 删除 + 数据库维护。"""

from __future__ import annotations

import sqlite3
from typing import Any, Callable

from PyQt5.QtCore import QDateTime, Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from db.exceptions import DuplicateRecordError
from db.models import OPERATOR, PROJECT_STATUS, label_of, now_text
from gui.context import AppContext
from gui.export_paths import choose_export_path, default_export_dir
from gui.widgets import (
    Card,
    confirm,
    make_button,
    set_table_columns,
    show_error,
    show_info,
)
from gui.workers import TaskRunner
from services.maintenance_service import MaintenanceService
from services.project_archive_service import ProjectPackageInfo


# ---------------------------------------------------------------------------
# 新建 / 编辑工程
# ---------------------------------------------------------------------------
class ProjectFormDialog(QDialog):
    """工程基础信息录入（字段与 t_project 一一对应）。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        project: sqlite3.Row | dict[str, Any] | None = None,
        device_hint: str = "",
    ) -> None:
        super().__init__(parent)
        self._project = project
        self.setWindowTitle("编辑工程" if project is not None else "新建工程")
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 14)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        def value(key: str, default: str = "") -> str:
            if project is None:
                return default
            try:
                item = project[key]
            except (KeyError, IndexError):
                return default
            return "" if item is None else str(item)

        self.no_edit = QLineEdit(value("project_no"))
        self.no_edit.setPlaceholderText("例如 2026-SH-001（唯一）")
        self.time_edit = QDateTimeEdit()
        self.time_edit.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.time_edit.setCalendarPopup(True)
        parsed = QDateTime.fromString(value("survey_time", now_text()), "yyyy-MM-dd HH:mm:ss")
        self.time_edit.setDateTime(parsed if parsed.isValid() else QDateTime.currentDateTime())

        self.site_edit = QLineEdit(value("site_name"))
        self.site_edit.setPlaceholderText("例如 某大厦 A 座")
        self.tester_edit = QLineEdit(value("tester"))
        self.tester_edit.setPlaceholderText("测试人员姓名")
        self.device_edit = QLineEdit(value("test_device", device_hint))
        self.device_edit.setPlaceholderText("手机型号 / 序列号（可自动带出当前设备）")

        self.operator_combo = QComboBox()
        self.operator_combo.addItem("未指定", "")
        for code, label in OPERATOR.items():
            self.operator_combo.addItem(label, code)
        index = self.operator_combo.findData(value("operator"))
        self.operator_combo.setCurrentIndex(index if index >= 0 else 0)

        self.spec_edit = QLineEdit(value("test_spec", "室内分布工程勘测表2"))
        self.spec_edit.setPlaceholderText("测试规范 / 验收标准")

        form.addRow("工程编号 *", self.no_edit)
        form.addRow("勘察时间 *", self.time_edit)
        form.addRow("站点名称 *", self.site_edit)
        form.addRow("测试人员", self.tester_edit)
        form.addRow("测试终端", self.device_edit)
        form.addRow("运营商", self.operator_combo)
        form.addRow("测试规范", self.spec_edit)
        layout.addLayout(form)

        hint = QLabel("工程编号唯一；创建后状态为「草稿」，开始采集会自动推进到「测试中」。")
        hint.setObjectName("cardHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> dict[str, Any]:
        return {
            "project_no": self.no_edit.text().strip(),
            "survey_time": self.time_edit.dateTime().toString("yyyy-MM-dd HH:mm:ss"),
            "site_name": self.site_edit.text().strip(),
            "tester": self.tester_edit.text().strip() or None,
            "test_device": self.device_edit.text().strip() or None,
            "operator": self.operator_combo.currentData() or None,
            "test_spec": self.spec_edit.text().strip() or None,
        }

    def accept(self) -> None:
        data = self.values()
        if not data["project_no"]:
            show_error(self, "新建工程", "工程编号不能为空")
            return
        if not data["site_name"]:
            show_error(self, "新建工程", "站点名称不能为空")
            return
        super().accept()


# ---------------------------------------------------------------------------
# 工程包导入预览
# ---------------------------------------------------------------------------
class ImportPreviewDialog(QDialog):
    """导入前展示工程包来源/统计，并允许修改新工程编号。"""

    def __init__(self, info: ProjectPackageInfo, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.info = info
        self.setWindowTitle("导入工程包")
        self.setMinimumWidth(620)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 14)
        layout.setSpacing(12)

        summary = QLabel(info.summary())
        summary.setObjectName("cardHint")
        summary.setWordWrap(True)
        summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(summary)

        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.no_edit = QLineEdit(info.suggested_project_no)
        self.no_edit.setPlaceholderText("导入后使用的工程编号（不能与现有工程重复）")
        form.addRow("导入后工程编号 *", self.no_edit)
        layout.addLayout(form)

        hint = QLabel(
            "导入会创建新工程，不会覆盖原工程；工程包中的主键、点位、会话、"
            "轨迹和附件路径会自动重新映射。缺失附件只提示，不阻断导入。"
        )
        hint.setObjectName("cardHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("开始导入")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def project_no(self) -> str:
        return self.no_edit.text().strip()

    def accept(self) -> None:
        if not self.project_no():
            show_error(self, "导入工程包", "工程编号不能为空")
            return
        super().accept()


# ---------------------------------------------------------------------------
# 历史数据清理
# ---------------------------------------------------------------------------
class CleanupDialog(QDialog):
    """选择要清理的工程状态与保留天数，先预览再删除。"""

    def __init__(self, service: MaintenanceService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.setWindowTitle("清理历史数据")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 14)
        layout.setSpacing(12)

        self.archived_check = QCheckBox("已归档工程（推荐）")
        self.archived_check.setChecked(True)
        self.completed_check = QCheckBox("已完成工程")
        self.draft_check = QCheckBox("草稿工程")
        layout.addWidget(self.archived_check)
        layout.addWidget(self.completed_check)
        layout.addWidget(self.draft_check)

        days_row = QHBoxLayout()
        days_row.addWidget(QLabel("只清理更新时间早于"))
        self.days_spin = QSpinBox()
        self.days_spin.setRange(0, 3650)
        self.days_spin.setSpecialValueText("不限")
        self.days_spin.setSuffix(" 天前")
        self.days_spin.setValue(30)
        days_row.addWidget(self.days_spin)
        days_row.addStretch(1)
        layout.addLayout(days_row)

        self.preview_label = QLabel("点击「仅预览」查看将删除的数据量")
        self.preview_label.setObjectName("warnLabel")
        self.preview_label.setWordWrap(True)
        layout.addWidget(self.preview_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("预览并继续")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        preview_btn = buttons.addButton("仅预览", QDialogButtonBox.ActionRole)
        preview_btn.clicked.connect(self.preview)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.preview()

    def options(self) -> tuple[tuple[str, ...], int | None]:
        statuses: list[str] = []
        if self.archived_check.isChecked():
            statuses.append("archived")
        if self.completed_check.isChecked():
            statuses.append("completed")
        if self.draft_check.isChecked():
            statuses.append("draft")
        days = self.days_spin.value()
        return tuple(statuses), (None if days == 0 else days)

    def preview(self) -> None:
        statuses, days = self.options()
        try:
            plan = self.service.plan_cleanup(statuses=statuses, older_than_days=days)
        except Exception as exc:  # noqa: BLE001 - 预览失败直接提示
            self.preview_label.setText(f"预览失败：{exc}")
            return
        self.preview_label.setText(plan.summary())


# ---------------------------------------------------------------------------
# 工程管理页
# ---------------------------------------------------------------------------
class ProjectPage(QWidget):
    """工程生命周期管理 + 数据库维护（全部经 ProjectService / MaintenanceService）。"""

    project_opened = pyqtSignal(int)
    resume_requested = pyqtSignal(int)
    database_changed = pyqtSignal()
    notify = pyqtSignal(str)

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.runner = TaskRunner()
        self._rows: dict[int, sqlite3.Row] = {}
        self._device_hint: Callable[[], str] = lambda: ""
        self._current_pid: int | None = None
        self._archive_busy = False
        self._build_ui()
        self.refresh()

    def set_device_hint_provider(self, provider: Callable[[], str]) -> None:
        self._device_hint = provider

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        title = QLabel("工程管理")
        title.setObjectName("sectionTitle")
        subtitle = QLabel("新建工程 -> 打开继续测试 -> 采样点配置；历史工程可归档 / 删除，数据库可备份还原")
        subtitle.setObjectName("sectionSub")
        subtitle.setWordWrap(True)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        refresh_btn = make_button("刷新列表", primary=True)
        refresh_btn.clicked.connect(self.refresh)
        header = QHBoxLayout()
        header.addLayout(title_box, 1)
        header.addWidget(refresh_btn)
        root.addLayout(header)

        list_card = Card("工程列表", "双击一行可直接打开")
        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self.keyword_edit = QLineEdit()
        self.keyword_edit.setPlaceholderText("按工程编号 / 站点名称搜索")
        self.keyword_edit.setClearButtonEnabled(True)
        self.keyword_edit.returnPressed.connect(self.refresh)
        self.status_combo = QComboBox()
        self.status_combo.addItem("全部状态", "")
        for code, label in PROJECT_STATUS.items():
            self.status_combo.addItem(label, code)
        self.status_combo.currentIndexChanged.connect(self.refresh)
        search_btn = make_button("查询")
        search_btn.clicked.connect(self.refresh)
        reset_btn = make_button("重置")
        reset_btn.clicked.connect(self._reset_filter)
        filter_row.addWidget(self.keyword_edit, 1)
        filter_row.addWidget(self.status_combo)
        filter_row.addWidget(search_btn)
        filter_row.addWidget(reset_btn)
        list_card.add_layout(filter_row)

        self.table = QTableWidget(0, 9)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        set_table_columns(
            self.table,
            ["工程编号", "站点名称", "运营商", "勘察时间", "状态", "点位", "完成", "进度", "更新时间"],
            [140, 190, 90, 150, 80, 60, 60, 70, 150],
        )
        self.table.itemSelectionChanged.connect(self._update_actions)
        self.table.doubleClicked.connect(lambda _index: self._open_project())
        list_card.add(self.table)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self.new_btn = make_button("新建工程", primary=True)
        self.new_btn.clicked.connect(self._create_project)
        self.edit_btn = make_button("编辑信息")
        self.edit_btn.clicked.connect(self._edit_project)
        self.open_btn = make_button("打开工程")
        self.open_btn.clicked.connect(self._open_project)
        self.resume_btn = make_button("继续测试")
        self.resume_btn.clicked.connect(self._resume_project)
        self.archive_btn = make_button("归档")
        self.archive_btn.clicked.connect(self._archive_project)
        self.import_btn = make_button("导入工程包")
        self.import_btn.setToolTip("从 .4gproj 工程包恢复一个全新工程（含照片/地图/地理源）")
        self.import_btn.clicked.connect(self._import_project)
        self.export_btn = make_button("导出工程包", tooltip="把当前工程导出为单个 .4gproj 文件")
        self.export_btn.clicked.connect(self._export_project)
        self.delete_btn = make_button("删除工程", danger=True)
        self.delete_btn.clicked.connect(self._delete_project)
        for button in (
            self.new_btn, self.edit_btn, self.open_btn, self.resume_btn,
            self.archive_btn, self.import_btn, self.export_btn, self.delete_btn,
        ):
            action_row.addWidget(button)
        action_row.addStretch(1)
        list_card.add_layout(action_row)
        root.addWidget(list_card, 3)

        db_card = Card("数据库维护", "直接拷贝 survey_data.db 即可迁移到另一台电脑")
        self.db_info_label = QLabel("正在读取数据库信息…")
        self.db_info_label.setObjectName("cardHint")
        self.db_info_label.setWordWrap(True)
        self.db_info_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.db_info_label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        db_card.add(self.db_info_label)

        db_row = QHBoxLayout()
        db_row.setSpacing(8)
        self.backup_btn = make_button("备份数据库", primary=True)
        self.backup_btn.clicked.connect(self._backup_database)
        self.restore_btn = make_button("还原数据库", danger=True)
        self.restore_btn.clicked.connect(self._restore_database)
        self.cleanup_btn = make_button("清理历史数据")
        self.cleanup_btn.clicked.connect(self._cleanup_database)
        self.vacuum_btn = make_button("整理数据库")
        self.vacuum_btn.clicked.connect(self._vacuum_database)
        self.folder_btn = make_button("打开所在目录")
        self.folder_btn.clicked.connect(self._open_db_folder)
        self.copy_path_btn = make_button("复制库路径")
        self.copy_path_btn.clicked.connect(self._copy_db_path)
        for button in (
            self.backup_btn, self.restore_btn, self.cleanup_btn,
            self.vacuum_btn, self.folder_btn, self.copy_path_btn,
        ):
            db_row.addWidget(button)
        db_row.addStretch(1)
        db_card.add_layout(db_row)
        root.addWidget(db_card)
        self._update_actions()

    # ------------------------------------------------------------------
    # 列表
    # ------------------------------------------------------------------
    def refresh(self) -> None:
        status = self.status_combo.currentData() or None
        keyword = self.keyword_edit.text().strip() or None
        try:
            rows = self.context.project_service.list_projects(status=status, keyword=keyword)
        except Exception as exc:  # noqa: BLE001 - 查询失败给中文提示
            show_error(self, "工程列表", exc)
            return
        self._rows = {int(row["project_id"]): row for row in rows}
        self.table.blockSignals(True)
        self.table.setRowCount(len(self._rows))
        for row_index, (project_id, row) in enumerate(self._rows.items()):
            total = int(row["point_total"] or 0)
            done = int(row["point_done"] or 0)
            percent = f"{done * 100 // total}%" if total else "—"
            values = [
                str(row["project_no"]),
                str(row["site_name"]),
                label_of(OPERATOR, row["operator"], "—"),
                str(row["survey_time"] or ""),
                label_of(PROJECT_STATUS, row["status"], str(row["status"])),
                str(total),
                str(done),
                percent,
                str(row["update_time"] or ""),
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if column == 0:
                    item.setData(Qt.UserRole, project_id)
                self.table.setItem(row_index, column, item)
        self.table.blockSignals(False)

        target = self._current_pid if self._current_pid in self._rows else None
        if target is None and self._rows:
            target = next(iter(self._rows))
        self._current_pid = target
        if target is not None:
            for row_index in range(self.table.rowCount()):
                item = self.table.item(row_index, 0)
                if item is not None and item.data(Qt.UserRole) == target:
                    self.table.selectRow(row_index)
                    break
        self._update_actions()
        self._refresh_db_info()

    def _reset_filter(self) -> None:
        self.keyword_edit.clear()
        self.status_combo.setCurrentIndex(0)
        self.refresh()

    def _current(self) -> tuple[int, sqlite3.Row] | None:
        row_index = self.table.currentRow()
        if row_index < 0:
            return None
        item = self.table.item(row_index, 0)
        if item is None:
            return None
        project_id = item.data(Qt.UserRole)
        if project_id is None:
            return None
        row = self._rows.get(int(project_id))
        return (int(project_id), row) if row is not None else None

    def _update_actions(self) -> None:
        current = self._current()
        has = current is not None
        status = str(current[1]["status"]) if has else ""
        self.edit_btn.setEnabled(has and status != "archived")
        self.open_btn.setEnabled(has)
        self.resume_btn.setEnabled(has and status != "archived")
        self.resume_btn.setText("继续测试" if status != "testing" else "进入测试")
        self.archive_btn.setEnabled(has and status != "archived")
        self.export_btn.setEnabled(has and not self._archive_busy)
        self.import_btn.setEnabled(not self._archive_busy)
        self.delete_btn.setEnabled(has)
        if has:
            self._current_pid = current[0]

    # ------------------------------------------------------------------
    # 工程操作
    # ------------------------------------------------------------------
    def _create_project(self) -> None:
        dialog = ProjectFormDialog(self, device_hint=self._device_hint())
        if dialog.exec_() != QDialog.Accepted:
            return
        try:
            project_id = self.context.project_service.create_project(dialog.values())
        except (DuplicateRecordError, ValueError) as exc:
            show_error(self, "新建工程", exc)
            return
        self._current_pid = project_id
        self.refresh()
        self.notify.emit(f"工程已创建：{dialog.values()['project_no']}")

    def _edit_project(self) -> None:
        current = self._current()
        if current is None:
            return
        project_id, row = current
        dialog = ProjectFormDialog(self, project=row)
        if dialog.exec_() != QDialog.Accepted:
            return
        try:
            self.context.project_service.update_project(project_id, **dialog.values())
        except (DuplicateRecordError, ValueError) as exc:
            show_error(self, "编辑工程", exc)
            return
        self.refresh()
        self.notify.emit(f"工程信息已更新：{dialog.values()['project_no']}")

    def _open_project(self) -> None:
        current = self._current()
        if current is None:
            return
        project_id, row = current
        self.project_opened.emit(project_id)
        self.notify.emit(f"已打开工程：{row['project_no']} {row['site_name']}")

    def _resume_project(self) -> None:
        current = self._current()
        if current is None:
            return
        project_id, row = current
        if str(row["status"]) == "archived":
            show_error(self, "继续测试", "工程已归档，不能继续测试（归档后仅能查看/删除）")
            return
        try:
            self.context.project_service.start_testing(project_id)
        except ValueError as exc:
            show_error(self, "继续测试", exc)
            return
        self.resume_requested.emit(project_id)
        self.notify.emit(f"已进入测试：{row['project_no']}（{row['site_name']}）")
        self.refresh()

    def _archive_project(self) -> None:
        current = self._current()
        if current is None:
            return
        project_id, row = current
        if not confirm(
            self,
            "归档工程",
            f"确定归档工程「{row['project_no']} {row['site_name']}」？\n归档后不能再添加采样点。",
        ):
            return
        try:
            self.context.project_service.archive_project(project_id)
        except ValueError as exc:
            show_error(self, "归档工程", exc)
            return
        self.refresh()
        self.notify.emit(f"工程已归档：{row['project_no']}")

    def _delete_project(self) -> None:
        current = self._current()
        if current is None:
            return
        project_id, row = current
        total = int(row["point_total"] or 0)
        if not confirm(
            self,
            "删除工程",
            f"确定删除工程「{row['project_no']} {row['site_name']}」？\n"
            f"将级联删除 {total} 个采样点及其全部射频/性能/拨测数据，且不可恢复。",
            danger=True,
        ):
            return
        try:
            self.context.project_service.delete_project(project_id)
        except Exception as exc:  # noqa: BLE001 - 界面只展示中文提示
            show_error(self, "删除工程", exc)
            return
        if self._current_pid == project_id:
            self._current_pid = None
        self.refresh()
        self.notify.emit(f"工程已删除：{row['project_no']}")

    # ------------------------------------------------------------------
    # 工程包导入 / 导出
    # ------------------------------------------------------------------
    def _set_archive_busy(self, busy: bool) -> None:
        self._archive_busy = busy
        self._update_actions()

    def _export_project(self) -> None:
        current = self._current()
        if current is None:
            return
        project_id, row = current
        project_no = str(row["project_no"])
        target = choose_export_path(
            self,
            self.context.settings,
            f"{project_no}_工程包",
            "4gproj",
            caption="导出工程包",
        )
        if target is None:
            return
        service = self.context.archive_service
        self._set_archive_busy(True)
        self.notify.emit(f"正在导出工程包：{project_no}…")
        self.runner.submit(
            lambda: service.export_project(project_id, target),
            self._on_export_done,
            self._on_archive_error,
            name="export_project",
        )

    def _on_export_done(self, result: object) -> None:
        self._set_archive_busy(False)
        summary = result.summary() if hasattr(result, "summary") else str(result)
        show_info(self, "导出工程包", summary)
        self.notify.emit(f"工程包已导出：{summary.splitlines()[0]}")

    def _import_project(self) -> None:
        source, _filter = QFileDialog.getOpenFileName(
            self,
            "导入工程包",
            str(default_export_dir(self.context.settings)),
            "4G 工程包 (*.4gproj);;所有文件 (*.*)",
        )
        if not source:
            return
        try:
            info = self.context.archive_service.inspect_package(source)
        except Exception as exc:  # noqa: BLE001 - 校验失败直接展示中文原因
            show_error(self, "导入工程包", exc)
            return
        dialog = ImportPreviewDialog(info, self)
        if dialog.exec_() != QDialog.Accepted:
            return
        project_no = dialog.project_no()
        service = self.context.archive_service
        self._set_archive_busy(True)
        self.notify.emit(f"正在导入工程包：{info.project_no}…")
        self.runner.submit(
            lambda: service.import_project(source, project_no=project_no),
            self._on_import_done,
            self._on_archive_error,
            name="import_project",
        )

    def _on_import_done(self, result: object) -> None:
        self._set_archive_busy(False)
        project_id = getattr(result, "project_id", None)
        if project_id is not None:
            self._current_pid = int(project_id)
        self.refresh()
        summary = result.summary() if hasattr(result, "summary") else str(result)
        show_info(self, "导入工程包", summary)
        # 先让所有页面重新加载列表，再发最终状态提示，避免被通用提示覆盖
        self.database_changed.emit()
        self.notify.emit(
            f"工程包已导入：{getattr(result, 'project_no', '')}（未自动打开）"
        )

    def _on_archive_error(self, exc: BaseException) -> None:
        self._set_archive_busy(False)
        show_error(self, "工程包操作失败", exc)
        self.notify.emit(f"工程包操作失败：{exc}")

    # ------------------------------------------------------------------
    # 数据库维护
    # ------------------------------------------------------------------
    def _refresh_db_info(self) -> None:
        try:
            info = self.context.maintenance_service.info()
        except Exception as exc:  # noqa: BLE001
            self.db_info_label.setText(f"读取数据库信息失败：{exc}")
            return
        path = str(info.path) if info.path else ":memory:"
        self.db_info_label.setText(
            f"{path}\nSchema v{info.schema_version} · {info.summary()}"
        )
        self.db_info_label.setToolTip(path)

    def _backup_database(self) -> None:
        service = self.context.maintenance_service
        default = str(service.backup_dir / service.default_backup_name())
        target, _filter = QFileDialog.getSaveFileName(
            self, "备份数据库", default, "SQLite 数据库 (*.db)"
        )
        if not target:
            return
        self.backup_btn.setEnabled(False)
        self.runner.submit(
            lambda: service.backup(target),
            self._on_backup_done,
            self._on_maintenance_error,
            name="backup_db",
        )

    def _on_backup_done(self, path: object) -> None:
        self.backup_btn.setEnabled(True)
        show_info(self, "备份数据库", f"备份完成：\n{path}")
        self.notify.emit(f"数据库已备份：{path}")
        self._refresh_db_info()

    def _restore_database(self) -> None:
        source, _filter = QFileDialog.getOpenFileName(
            self, "选择数据库备份", str(self.context.maintenance_service.backup_dir), "SQLite 数据库 (*.db)"
        )
        if not source:
            return
        if not confirm(
            self,
            "还原数据库",
            f"将用下面的备份覆盖当前数据库：\n{source}\n\n"
            "还原前会自动保留一份安全副本；还原后当前未提交的界面数据会失效。确定继续？",
            danger=True,
        ):
            return
        service = self.context.maintenance_service
        self.restore_btn.setEnabled(False)
        self.runner.submit(
            lambda: service.restore(source),
            self._on_restore_done,
            self._on_maintenance_error,
            name="restore_db",
        )

    def _on_restore_done(self, safety: object) -> None:
        self.restore_btn.setEnabled(True)
        safety_text = f"\n还原前副本：{safety}" if safety else ""
        show_info(self, "还原数据库", f"数据库已还原。{safety_text}")
        self.notify.emit("数据库已还原")
        self._current_pid = None
        self.refresh()
        self.database_changed.emit()

    def _cleanup_database(self) -> None:
        dialog = CleanupDialog(self.context.maintenance_service, self)
        if dialog.exec_() != QDialog.Accepted:
            return
        statuses, days = dialog.options()
        try:
            plan = self.context.maintenance_service.plan_cleanup(
                statuses=statuses, older_than_days=days
            )
        except ValueError as exc:
            show_error(self, "清理历史数据", exc)
            return
        if plan.projects == 0:
            show_info(self, "清理历史数据", "没有符合条件的历史工程")
            return
        if not confirm(self, "清理历史数据", plan.summary() + "\n\n确定删除？", danger=True):
            return
        self.cleanup_btn.setEnabled(False)
        self.runner.submit(
            lambda: self.context.maintenance_service.cleanup(
                statuses=statuses, older_than_days=days
            ),
            self._on_cleanup_done,
            self._on_maintenance_error,
            name="cleanup_db",
        )

    def _on_cleanup_done(self, result: object) -> None:
        self.cleanup_btn.setEnabled(True)
        summary = result.summary() if hasattr(result, "summary") else str(result)
        show_info(self, "清理历史数据", summary)
        self.notify.emit(summary)
        self.refresh()

    def _vacuum_database(self) -> None:
        if not confirm(self, "整理数据库", "整理会重建数据库文件并回收空间，期间请勿关闭软件。继续？"):
            return
        self.vacuum_btn.setEnabled(False)
        self.runner.submit(
            self.context.maintenance_service.vacuum,
            self._on_vacuum_done,
            self._on_maintenance_error,
            name="vacuum_db",
        )

    def _on_vacuum_done(self, _result: object) -> None:
        self.vacuum_btn.setEnabled(True)
        show_info(self, "整理数据库", "数据库整理完成")
        self.notify.emit("数据库整理完成")
        self.refresh()

    def _open_db_folder(self) -> None:
        path = self.context.db_path
        if path is None:
            show_error(self, "数据库维护", "当前是内存数据库，没有本地文件")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))

    def _copy_db_path(self) -> None:
        path = self.context.db_path
        if path is None:
            show_error(self, "数据库维护", "当前是内存数据库，没有本地文件")
            return
        from PyQt5.QtWidgets import QApplication

        QApplication.clipboard().setText(str(path))
        self.notify.emit(f"数据库路径已复制：{path}")

    def _on_maintenance_error(self, exc: BaseException) -> None:
        for button in (self.backup_btn, self.restore_btn, self.cleanup_btn, self.vacuum_btn):
            button.setEnabled(True)
        show_error(self, "数据库维护失败", exc)
        self.notify.emit(f"数据库维护失败：{exc}")

    def stop(self) -> None:
        self.runner.wait(5000)






