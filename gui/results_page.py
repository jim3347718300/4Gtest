"""结果与报告页：工程汇总、点位结果、明细查看、CSV / PDF 导出。

页面只读：所有查询都经 ``QueryService``，导出列定义在 ``gui.exporters``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PyQt5.QtCore import Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from db.models import CALL_RESULT, EVENT_TYPE, GNSS_CONSTELLATION, POINT_STATUS, PROJECT_STATUS, label_of
from gui.context import AppContext
from gui.exporters import (
    build_report_html,
    export_event_csv,
    export_gnss_csv,
    export_gnss_satellite_csv,
    export_neighbor_csv,
    export_performance_csv,
    export_serving_csv,
    export_summary_csv,
    export_voice_csv,
    timestamp_name,
    write_pdf_report,
)
from gui.widgets import Card, make_button, select_row_by_data, set_table_columns, show_error, show_info
from services.analysis_service import AnalysisService

_STATUS_COLORS = {
    "done": "#15803d",
    "testing": "#1d4ed8",
    "failed": "#b91c1c",
    "skipped": "#6b7280",
    "pending": "#334155",
}


def _fmt(value: Any, unit: str = "") -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, float):
        return f"{value:g}{unit}"
    return f"{value}{unit}"


def _coord_text(latitude: Any, longitude: Any) -> str:
    """经纬度固定 6 位小数（约 0.1m 分辨率），缺失时显示 — 而不是 0,0。"""
    if latitude is None or longitude is None:
        return "—"
    try:
        return f"{float(latitude):.6f}, {float(longitude):.6f}"
    except (TypeError, ValueError):
        return "—"


class ResultsPage(QWidget):
    """工程结果汇总、点位明细、语音拨测与报告导出。"""

    notify = pyqtSignal(str)
    project_changed = pyqtSignal(int)

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.analysis_service = context.analysis_service or AnalysisService(context.db)
        self._project_id: int | None = None
        self._floor: str | None = None
        self._point_id: int | None = None
        self._points: list[Any] = []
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

        title = QLabel("结果与报告")
        title.setObjectName("sectionTitle")
        subtitle = QLabel("工程汇总 / 点位结果 / 服务小区与邻区明细 / 语音拨测 / CSV 与 PDF 导出")
        subtitle.setObjectName("sectionSub")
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
        header.addWidget(QLabel("楼层"))
        self.floor_combo = QComboBox()
        self.floor_combo.setMinimumWidth(110)
        self.floor_combo.currentIndexChanged.connect(self._on_floor_changed)
        header.addWidget(self.floor_combo)
        self.refresh_btn = make_button("刷新", primary=True)
        self.refresh_btn.clicked.connect(self.refresh)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        summary_card = Card("工程汇总", "数据来自只读视图与查询服务，不会修改采集结果")
        self.summary_label = QLabel("请选择工程")
        self.summary_label.setObjectName("resultLabel")
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        summary_card.add(self.summary_label)
        root.addWidget(summary_card)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.export_summary_btn = make_button("导出点位 CSV", primary=True)
        self.export_summary_btn.clicked.connect(self._export_summary)
        self.export_serving_btn = make_button("导出服务小区明细 CSV")
        self.export_serving_btn.clicked.connect(self._export_serving)
        self.export_neighbor_btn = make_button("导出邻区 CSV")
        self.export_neighbor_btn.clicked.connect(self._export_neighbor)
        self.export_event_btn = make_button("导出事件 CSV")
        self.export_event_btn.clicked.connect(self._export_event)
        self.export_gnss_btn = make_button("导出定位 CSV")
        self.export_gnss_btn.clicked.connect(self._export_gnss)
        self.export_satellite_btn = make_button("导出卫星 CSV")
        self.export_satellite_btn.clicked.connect(self._export_satellite)
        self.export_voice_btn = make_button("导出拨测 CSV")
        self.export_voice_btn.clicked.connect(self._export_voice)
        self.export_perf_btn = make_button("导出性能 CSV")
        self.export_perf_btn.clicked.connect(self._export_performance)
        self.export_pdf_btn = make_button("导出 PDF 报告", primary=True)
        self.export_pdf_btn.clicked.connect(self._export_pdf)
        self.open_dir_btn = make_button("打开导出目录")
        self.open_dir_btn.clicked.connect(self._open_export_dir)
        for widget in (
            self.export_summary_btn,
            self.export_serving_btn,
            self.export_neighbor_btn,
            self.export_event_btn,
            self.export_gnss_btn,
            self.export_satellite_btn,
            self.export_voice_btn,
            self.export_perf_btn,
            self.export_pdf_btn,
            self.open_dir_btn,
        ):
            actions.addWidget(widget)
        actions.addStretch(1)
        root.addLayout(actions)

        self.splitter = QSplitter(Qt.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_points_card())
        self.splitter.addWidget(self._build_detail_card())
        self.splitter.setSizes([390, 360])
        settings = self.context.settings
        sizes = settings.splitter_sizes("results") if settings is not None else []
        if len(sizes) == 2:
            self.splitter.setSizes(sizes)
        self.splitter.splitterMoved.connect(self._save_splitter)
        root.addWidget(self.splitter, 1)
        self._set_export_enabled(False)

    def _build_points_card(self) -> Card:
        card = Card("点位结果", "选中点位即可查看明细；指标为空表示该步骤尚未执行")
        self.point_table = QTableWidget(0, 14)
        self.point_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.point_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.point_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.point_table.setAlternatingRowColors(True)
        self.point_table.verticalHeader().setVisible(False)
        set_table_columns(
            self.point_table,
            [
                "楼层", "点位", "状态", "采样", "RSRP均", "RSRP最小", "SINR均",
                "Ping", "丢包%", "下载M", "上传M", "拨测", "MOS", "经纬度",
            ],
            [58, 160, 72, 56, 76, 82, 70, 66, 60, 66, 66, 56, 56, 180],
        )
        self.point_table.itemSelectionChanged.connect(self._on_point_selected)
        card.add(self.point_table)
        self.points_info = QLabel("—")
        self.points_info.setObjectName("cardHint")
        card.add(self.points_info)
        return card

    def _build_detail_card(self) -> Card:
        card = Card("点位明细", "选择点位的服务小区 / 邻区 / 性能 / 语音 / 事件原始记录")
        self.tabs = QTabWidget()
        self.serving_table = self._make_table(
            ["时间", "PCI", "EARFCN", "频段", "RSRP", "RSRQ", "SINR", "RSSI", "MAC"],
            [150, 56, 80, 60, 74, 70, 66, 76, 80],
        )
        self.neighbor_table = self._make_table(
            ["时间", "PCI", "EARFCN", "频段", "RSRP", "RSRQ", "同频", "切换候选"],
            [150, 56, 80, 60, 74, 70, 56, 80],
        )
        self.performance_table = self._make_table(
            ["Ping均值(ms)", "丢包率(%)", "下载(Mbps)", "上传(Mbps)", "测试时间"],
            [110, 92, 110, 110, 160],
        )
        self.voice_table = self._make_table(
            ["序号", "测试时间", "通话(s)", "MOS", "结果", "备注"],
            [56, 150, 80, 70, 80, 180],
        )
        self.event_table = self._make_table(
            ["时间", "类型", "详情", "PCI前", "PCI后"],
            [150, 100, 300, 64, 64],
        )
        self.gnss_table = self._make_table(
            ["经纬度", "海拔(m)", "水平精度(m)", "定位卫星", "平均/最强CN0", "定位时间", "来源"],
            [190, 80, 100, 86, 130, 150, 90],
        )
        self.satellite_table = self._make_table(
            ["星座", "卫星编号", "CN0(dBHz)", "仰角(°)", "方位(°)", "参与定位", "采样时间"],
            [80, 80, 90, 76, 76, 80, 150],
        )
        self.tabs.addTab(self.serving_table, "服务小区")
        self.tabs.addTab(self.neighbor_table, "邻区")
        self.tabs.addTab(self.gnss_table, "卫星定位")
        self.tabs.addTab(self.satellite_table, "卫星明细")
        self.tabs.addTab(self.performance_table, "性能")
        self.tabs.addTab(self.voice_table, "语音拨测")
        self.tabs.addTab(self.event_table, "事件")
        card.add(self.tabs)
        return card

    @staticmethod
    def _make_table(headers: list[str], widths: list[int]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.verticalHeader().setVisible(False)
        set_table_columns(table, headers, widths)
        return table

    # ------------------------------------------------------------------
    # 工程 / 楼层
    # ------------------------------------------------------------------
    def reload_projects(self) -> None:
        previous = self._project_id or self._preferred_project_id
        self._preferred_project_id = None
        try:
            rows = self.context.project_service.list_projects()
        except Exception as exc:  # noqa: BLE001
            show_error(self, "结果与报告", exc)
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
        self._point_id = None
        self._fill_floors()
        self.refresh()
        if self._project_id is not None:
            self.project_changed.emit(self._project_id)

    def _fill_floors(self) -> None:
        current = self.floor_combo.currentData()
        floors: list[str] = []
        if self._project_id is not None:
            try:
                floors = self.analysis_service.floor_options(self._project_id)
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

    def _on_floor_changed(self, _index: int = -1) -> None:
        self._floor = self.floor_combo.currentData()
        self._point_id = None
        self.refresh()

    def _save_splitter(self, *_args: object) -> None:
        settings = self.context.settings
        if settings is not None:
            settings.save_splitter("results", self.splitter.sizes())

    # ------------------------------------------------------------------
    # 刷新 / 汇总
    # ------------------------------------------------------------------
    def refresh(self) -> None:
        if self._project_id is None:
            self.summary_label.setText("请选择工程")
            self.point_table.setRowCount(0)
            self.points_info.setText("—")
            self._clear_details()
            self._set_export_enabled(False)
            return
        try:
            project = dict(self.context.project_service.require_project(self._project_id))
            aggregate = self.context.query_service.project_aggregate(
                self._project_id, self._floor
            )
            rows = self.context.query_service.point_list(self._project_id, self._floor)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "结果与报告", exc)
            return
        self._points = list(rows)
        self._fill_summary(project, aggregate)
        self._fill_points(rows)
        self._set_export_enabled(True)

    def _fill_summary(self, project: dict[str, Any], aggregate: dict[str, Any]) -> None:
        stats = dict(aggregate.get("points") or {})
        serving = dict(aggregate.get("serving") or {})
        performance = dict(aggregate.get("performance") or {})
        total = int(stats.get("total") or 0)
        done = int(stats.get("done") or 0)
        failed = int(stats.get("failed") or 0)
        pending = int(stats.get("pending") or 0)
        scope = f"楼层 {self._floor}" if self._floor else "全工程"
        self.summary_label.setText(
            f"{project.get('project_no')} · {project.get('site_name')} · "
            f"{label_of(PROJECT_STATUS, project.get('status'), str(project.get('status') or ''))}    "
            f"统计范围：{scope}    点位 {done}/{total}（失败 {failed}，待测 {pending}）\n"
            f"射频：RSRP 均值 {_fmt(serving.get('rsrp_avg'), ' dBm')} / 最小 "
            f"{_fmt(serving.get('rsrp_min'), ' dBm')}，SINR 均值 {_fmt(serving.get('sinr_avg'), ' dB')}    "
            f"性能：Ping {_fmt(performance.get('ping_avg'), ' ms')} / 丢包 "
            f"{_fmt(performance.get('ping_loss_avg'), ' %')}，下载 {_fmt(performance.get('download_avg'), ' Mbps')} / "
            f"上传 {_fmt(performance.get('upload_avg'), ' Mbps')}"
        )

    def _fill_points(self, rows: list[Any]) -> None:
        previous = self._point_id
        self.point_table.blockSignals(True)
        self.point_table.setRowCount(len(rows))
        done = 0
        for index, row in enumerate(rows):
            status = str(row["test_status"] or "pending")
            done += int(status == "done")
            values = [
                _fmt(row["floor"]),
                _fmt(row["point_name"]),
                label_of(POINT_STATUS, status, status),
                _fmt(row["serving_sample_cnt"]),
                _fmt(row["rsrp_avg"]),
                _fmt(row["rsrp_min"]),
                _fmt(row["sinr_avg"]),
                _fmt(row["ping_avg"]),
                _fmt(row["ping_loss"]),
                _fmt(row["download_speed"]),
                _fmt(row["upload_speed"]),
                _fmt(row["call_cnt"]),
                _fmt(row["avg_call_quality"]),
                _coord_text(row["gnss_latitude"], row["gnss_longitude"]),
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if column == 1:
                    item.setData(Qt.UserRole, int(row["point_id"]))
                if column == 2:
                    item.setForeground(QColor(_STATUS_COLORS.get(status, "#334155")))
                rsrp_value = row["rsrp_avg"] if column == 4 else row["rsrp_min"] if column == 5 else None
                if column in (4, 5) and rsrp_value is not None:
                    value = float(rsrp_value)
                    item.setForeground(
                        QColor("#16a34a" if value >= -95 else "#d97706" if value >= -105 else "#dc2626")
                    )
                self.point_table.setItem(index, column, item)
        self.point_table.blockSignals(False)
        self.points_info.setText(
            f"当前筛选 {len(rows)} 个点位，已完成 {done} 个；"
            f"选中点位可查看服务小区 / 邻区 / 性能 / 语音 / 事件明细"
        )
        target = previous
        if target is None and rows:
            target = int(rows[0]["point_id"])
        if target is not None:
            row_index = select_row_by_data(self.point_table, 1, target)
            if row_index >= 0:
                self._point_id = target
                self._load_point_detail(target)
                return
        self._point_id = None
        self._clear_details()

    # ------------------------------------------------------------------
    # 明细
    # ------------------------------------------------------------------
    def _on_point_selected(self) -> None:
        row = self.point_table.currentRow()
        if row < 0:
            return
        item = self.point_table.item(row, 1)
        if item is None:
            return
        value = item.data(Qt.UserRole)
        if value is None:
            return
        self._point_id = int(value)
        self._load_point_detail(self._point_id)

    def _load_point_detail(self, point_id: int) -> None:
        try:
            serving = self.context.query_service.serving_records(point_id)
            neighbors = self.context.query_service.neighbor_records(point_id)
            performance = self.context.query_service.performance(point_id) or {}
            voices = self.context.query_service.voice_calls(point_id)
            events = self.context.query_service.point_events(point_id)
            gnss = self.context.query_service.point_gnss(point_id)
            satellites = self.context.query_service.point_gnss_satellites(point_id)
        except Exception as exc:  # noqa: BLE001
            self.notify.emit(f"读取点位明细失败：{exc}")
            return
        self._fill_serving(serving)
        self._fill_neighbors(neighbors)
        self._fill_performance(performance)
        self._fill_voice(voices)
        self._fill_events(events)
        self._fill_gnss(gnss, satellites)

    def _fill_serving(self, rows: list[Any]) -> None:
        self.serving_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            self._fill_row(
                self.serving_table,
                index,
                [
                    row["sample_time"],
                    _fmt(row["pci"]),
                    _fmt(row["earfcn_dl"]),
                    _fmt(row["band"]),
                    _fmt(row["rsrp"]),
                    _fmt(row["rsrq"]),
                    _fmt(row["sinr"]),
                    _fmt(row["rssi"]),
                    _fmt(row["mac_throughput"]),
                ],
            )

    def _fill_neighbors(self, rows: list[Any]) -> None:
        self.neighbor_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            self._fill_row(
                self.neighbor_table,
                index,
                [
                    row["sample_time"],
                    _fmt(row["pci"]),
                    _fmt(row["earfcn"]),
                    _fmt(row["band"]),
                    _fmt(row["rsrp"]),
                    _fmt(row["rsrq"]),
                    "是" if int(row["is_same_freq"] or 0) else "否",
                    "是" if int(row["is_handover_candidate"] or 0) else "",
                ],
            )

    def _fill_performance(self, row: dict[str, Any]) -> None:
        if not row:
            self.performance_table.setRowCount(0)
            return
        self.performance_table.setRowCount(1)
        self._fill_row(
            self.performance_table,
            0,
            [
                _fmt(row.get("ping_avg")),
                _fmt(row.get("ping_loss")),
                _fmt(row.get("download_speed")),
                _fmt(row.get("upload_speed")),
                _fmt(row.get("test_time")),
            ],
        )

    def _fill_voice(self, rows: list[Any]) -> None:
        self.voice_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            result = label_of(CALL_RESULT, row["call_result"], str(row["call_result"] or ""))
            self._fill_row(
                self.voice_table,
                index,
                [
                    _fmt(row["call_index"]),
                    _fmt(row["test_time"]),
                    _fmt(row["call_duration"]),
                    _fmt(row["call_quality"]),
                    result,
                    "",
                ],
            )

    def _fill_events(self, rows: list[Any]) -> None:
        self.event_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            try:
                _label, message = self.analysis_service.describe_event(row)
            except Exception:  # noqa: BLE001
                message = str(row["event_detail"] or "")
            self._fill_row(
                self.event_table,
                index,
                [
                    _fmt(row["event_time"]),
                    label_of(EVENT_TYPE, row["event_type"], str(row["event_type"] or "")),
                    message,
                    _fmt(row["before_pci"]),
                    _fmt(row["after_pci"]),
                ],
            )

    def _fill_gnss(self, row: dict[str, Any] | None, satellites: list[Any]) -> None:
        """定位结果 + 卫星明细；没有定位时写明原因，不显示 0,0。"""
        self.gnss_table.clearSpans()
        self.satellite_table.setRowCount(len(satellites))
        if not row:
            self.gnss_table.setRowCount(1)
            item = QTableWidgetItem("该点位没有定位记录（室内 / 未开定位 / 旧版 APK）")
            item.setForeground(QColor("#6b7280"))
            self.gnss_table.setItem(0, 0, item)
            self.gnss_table.setSpan(0, 0, 1, self.gnss_table.columnCount())
            return
        self.gnss_table.setRowCount(1)
        used = row.get("used_in_fix")
        visible = row.get("satellite_count")
        satellite_text = "—" if visible is None else f"{'—' if used is None else used}/{visible}"
        mean_cn0 = row.get("mean_cn0")
        max_cn0 = row.get("max_cn0")
        cn0_text = (
            "—"
            if mean_cn0 is None and max_cn0 is None
            else f"{'—' if mean_cn0 is None else f'{float(mean_cn0):g}'}"
            f" / {'—' if max_cn0 is None else f'{float(max_cn0):g}'} dBHz"
        )
        self._fill_row(
            self.gnss_table,
            0,
            [
                _coord_text(row.get("latitude"), row.get("longitude")),
                row.get("altitude"),
                row.get("accuracy_h"),
                satellite_text,
                cn0_text,
                row.get("fix_time") or row.get("sample_time"),
                row.get("provider") or row.get("source"),
            ],
        )
        for index, satellite in enumerate(satellites):
            self._fill_row(
                self.satellite_table,
                index,
                [
                    label_of(
                        GNSS_CONSTELLATION,
                        satellite["constellation"],
                        str(satellite["constellation"] or ""),
                    ),
                    satellite["svid"],
                    satellite["cn0"],
                    satellite["elevation"],
                    satellite["azimuth"],
                    "是" if int(satellite["used_in_fix"] or 0) else "否",
                    satellite["sample_time"],
                ],
            )

    @staticmethod
    def _fill_row(table: QTableWidget, row_index: int, values: list[Any]) -> None:
        for column, value in enumerate(values):
            table.setItem(row_index, column, QTableWidgetItem(_fmt(value)))

    def _clear_details(self) -> None:
        for table in (
            self.serving_table,
            self.neighbor_table,
            self.gnss_table,
            self.satellite_table,
            self.performance_table,
            self.voice_table,
            self.event_table,
        ):
            table.setRowCount(0)
            table.clearSpans()

    # ------------------------------------------------------------------
    # 导出
    # ------------------------------------------------------------------
    def _set_export_enabled(self, enabled: bool) -> None:
        for widget in (
            self.export_summary_btn,
            self.export_serving_btn,
            self.export_neighbor_btn,
            self.export_event_btn,
            self.export_gnss_btn,
            self.export_satellite_btn,
            self.export_voice_btn,
            self.export_perf_btn,
            self.export_pdf_btn,
            self.open_dir_btn,
        ):
            widget.setEnabled(enabled)

    def _choose_export_path(self, prefix: str, suffix: str) -> Path | None:
        settings = self.context.settings
        start_dir = settings.export_dir() if settings is not None else ""
        if not start_dir:
            start_dir = str(Path.home())
        default = str(Path(start_dir) / timestamp_name(prefix, suffix))
        path_text, _filter = QFileDialog.getSaveFileName(
            self,
            "选择保存位置",
            default,
            f"{suffix.upper()} 文件 (*.{suffix});;所有文件 (*.*)",
        )
        if not path_text:
            return None
        path = Path(path_text)
        if path.suffix.lower() != f".{suffix}":
            path = path.with_suffix(f".{suffix}")
        if settings is not None:
            settings.set_export_dir(path.parent)
            settings.sync()
        return path

    def _project_prefix(self) -> str:
        if self._project_id is None:
            return "测试结果"
        project = self.context.project_service.get_project(self._project_id)
        if project is None:
            return "测试结果"
        project_no = str(project["project_no"] or "").strip()
        return f"{project_no}_测试结果" if project_no else f"工程{self._project_id}_测试结果"

    def _export_prefix(self) -> str:
        prefix = self._project_prefix()
        return f"{prefix}_{self._floor}" if self._floor else prefix

    def _export_summary(self) -> None:
        if self._project_id is None:
            return
        path = self._choose_export_path(f"{self._export_prefix()}_点位", "csv")
        if path is None:
            return
        try:
            rows = self.context.query_service.export_rows(self._project_id, self._floor)
            export_summary_csv(path, rows)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "导出点位 CSV", exc)
            return
        self._done(f"已导出点位 CSV：{path}")

    def _export_serving(self) -> None:
        if self._project_id is None:
            return
        path = self._choose_export_path(f"{self._export_prefix()}_服务小区明细", "csv")
        if path is None:
            return
        try:
            rows = self.context.query_service.export_serving_detail(
                self._project_id, self._floor
            )
            export_serving_csv(path, rows)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "导出服务小区明细", exc)
            return
        self._done(f"已导出服务小区明细：{path}")

    def _export_neighbor(self) -> None:
        if self._project_id is None:
            return
        path = self._choose_export_path(f"{self._export_prefix()}_邻区明细", "csv")
        if path is None:
            return
        try:
            rows = self.context.query_service.export_neighbor_detail(
                self._project_id, self._floor
            )
            export_neighbor_csv(path, rows)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "导出邻区 CSV", exc)
            return
        self._done(f"已导出邻区 CSV：{path}")

    def _export_event(self) -> None:
        if self._project_id is None:
            return
        path = self._choose_export_path(f"{self._export_prefix()}_事件明细", "csv")
        if path is None:
            return
        try:
            rows = self.context.query_service.export_event_detail(
                self._project_id, self._floor
            )
            export_event_csv(path, rows)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "导出事件 CSV", exc)
            return
        self._done(f"已导出事件 CSV：{path}")

    def _export_gnss(self) -> None:
        if self._project_id is None:
            return
        path = self._choose_export_path(f"{self._export_prefix()}_定位明细", "csv")
        if path is None:
            return
        try:
            rows = self.context.query_service.export_gnss_detail(
                self._project_id, self._floor
            )
            export_gnss_csv(path, rows)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "导出定位 CSV", exc)
            return
        self._done(f"已导出定位 CSV：{path}")

    def _export_satellite(self) -> None:
        if self._project_id is None:
            return
        path = self._choose_export_path(f"{self._export_prefix()}_卫星明细", "csv")
        if path is None:
            return
        try:
            rows = self.context.query_service.export_gnss_satellite_detail(
                self._project_id, self._floor
            )
            export_gnss_satellite_csv(path, rows)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "导出卫星 CSV", exc)
            return
        self._done(f"已导出卫星 CSV：{path}")

    def _export_voice(self) -> None:
        if self._project_id is None:
            return
        path = self._choose_export_path(f"{self._export_prefix()}_语音拨测", "csv")
        if path is None:
            return
        try:
            rows = self.context.query_service.voice_calls_by_project(
                self._project_id, self._floor
            )
            export_voice_csv(path, rows)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "导出拨测 CSV", exc)
            return
        self._done(f"已导出拨测 CSV：{path}")

    def _export_performance(self) -> None:
        if self._project_id is None:
            return
        path = self._choose_export_path(f"{self._export_prefix()}_性能测试", "csv")
        if path is None:
            return
        try:
            rows = self.context.query_service.performance_by_project(
                self._project_id, self._floor
            )
            export_performance_csv(path, rows)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "导出性能 CSV", exc)
            return
        self._done(f"已导出性能 CSV：{path}")

    def _export_pdf(self) -> None:
        if self._project_id is None:
            return
        path = self._choose_export_path(f"{self._export_prefix()}_报告", "pdf")
        if path is None:
            return
        try:
            project = dict(self.context.project_service.require_project(self._project_id))
            aggregate = self.context.query_service.project_aggregate(
                self._project_id, self._floor
            )
            points = self.context.query_service.export_rows(self._project_id, self._floor)
            voices = self.context.query_service.voice_calls_by_project(
                self._project_id, self._floor
            )
            html_text = build_report_html(
                project, aggregate, points, voices, floor=self._floor
            )
            write_pdf_report(path, html_text)
        except Exception as exc:  # noqa: BLE001
            show_error(self, "导出 PDF 报告", exc)
            return
        self._done(f"已导出 PDF 报告：{path}")

    def _done(self, message: str) -> None:
        self.notify.emit(message)
        show_info(self, "导出完成", message)

    def _open_export_dir(self) -> None:
        settings = self.context.settings
        folder = settings.export_dir() if settings is not None else ""
        if not folder:
            show_error(self, "打开导出目录", "还没有导出过文件，请先导出一次")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
