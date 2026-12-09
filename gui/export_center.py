"""导出中心：把分散在各页的 CSV / PDF 导出集中到一个对话框。

* 导出规格（名称、文件名、取数方法、写文件方法）集中在 ``EXPORT_SPECS``；
* 数据只来自 ``QueryService``，界面层不写 SQL；
* 支持一次勾选多项导出到带时间戳的批次目录，并可打包 ZIP。

Parallel-development boundary:
    * Add a new export by appending one ``ExportSpec``; do not add another
      button to a result page.
    * ``ExportRunner`` is a pure data -> file contract. It must not mutate
      project/test data and must return the number of exported rows.
    * A single failing spec is isolated: other files still export, and the
      dialog reports a partial-failure summary.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from PyQt5.QtCore import Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices, QImage, QPainter
from PyQt5.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from gui.context import AppContext
from gui.export_paths import choose_export_directory
from gui.exporters import (
    export_event_csv,
    export_gnss_csv,
    export_gnss_satellite_csv,
    export_neighbor_csv,
    export_performance_csv,
    export_serving_csv,
    export_summary_csv,
    export_voice_csv,
    safe_filename_component,
    write_pdf_report,
)
from gui.indoor_heatmap_renderer import heatmap_legend_image, heatmap_overlay_image
from gui.map_image import qimage_from_bytes
from gui.report_document import HeatmapReportPage, build_detailed_report
from gui.widgets import make_button, show_error, show_info

# Contract: run(context, project_id, floor, target_path) -> exported row count.
# Implementations must write exactly to target_path and must be read-only with
# respect to the database.
ExportRunner = Callable[[AppContext, int, str | None, Path], int]


@dataclass(frozen=True)
class ExportSpec:
    """一种可导出的结果类型。"""

    key: str
    group: str
    title: str
    filename: str
    hint: str
    run: ExportRunner


def _rows_spec(
    key: str,
    group: str,
    title: str,
    filename: str,
    hint: str,
    loader: str,
    writer: Callable[[str | Path, Iterable[Any]], Path],
) -> ExportSpec:
    """构造一个「QueryService 取数 -> exporters 写 CSV」的规格。"""

    def run(context: AppContext, project_id: int, floor: str | None, path: Path) -> int:
        rows = getattr(context.query_service, loader)(project_id, floor)
        writer(path, rows)
        return len(rows)

    return ExportSpec(key, group, title, filename, hint, run)


def _compose_heatmap_image(base: QImage | None, data: Any, *, max_width: int = 1600) -> QImage:
    """把透明热力图叠到平面图上（只读渲染，不改动任何图层）。"""
    overlay = heatmap_overlay_image(data, alpha=180)
    if base is not None and not base.isNull():
        canvas = QImage(base.size(), QImage.Format_ARGB32_Premultiplied)
        canvas.fill(QColor("#ffffff"))
        painter = QPainter(canvas)
        try:
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            painter.drawImage(0, 0, base)
            painter.drawImage(
                0,
                0,
                overlay.scaled(
                    base.size(),
                    Qt.IgnoreAspectRatio,
                    Qt.SmoothTransformation,
                ),
            )
        finally:
            painter.end()
    else:
        canvas = overlay
    if canvas.width() > max_width:
        canvas = canvas.scaledToWidth(max_width, Qt.SmoothTransformation)
    return canvas


def _heatmap_pages(
    context: AppContext,
    project_id: int,
    floor: str | None,
) -> list[HeatmapReportPage]:
    """为 PDF 末尾附页生成热力图；没有平面图或渲染失败时安静跳过。"""
    service = getattr(context, "indoor_heatmap_service", None)
    map_service = getattr(context, "map_service", None)
    if service is None or map_service is None:
        return []
    try:
        maps = list(map_service.list_floor_maps(project_id))
    except Exception:  # noqa: BLE001 - 热力图是附加页，不能阻断主报告
        return []
    pages: list[HeatmapReportPage] = []
    for layer_meta in maps:
        map_floor = str(layer_meta["floor"] or "")
        if floor is not None and map_floor != floor:
            continue
        map_id = int(layer_meta["map_id"])
        try:
            layers = list(
                service.list_layers(project_id, map_id, include_scan=True)
            )
            if not layers:
                continue
            layer_key = "all" if any(layer.key == "all" for layer in layers) else layers[0].key
            data = service.build_heatmap(
                project_id, map_id, layer_key, "rsrp", include_scan=True
            )
            base: QImage | None = None
            try:
                payload = map_service.load_map_image(map_id)
                base = qimage_from_bytes(payload.data)
            except Exception:  # noqa: BLE001 - 无底图时仍输出透明热力图
                base = None
            image = _compose_heatmap_image(base, data)
            if image.isNull():
                continue
            pages.append(
                HeatmapReportPage(
                    title=f"{map_floor} · {data.layer_label} · RSRP 热力图",
                    image=image,
                    subtitle=f"{layer_meta['layer_name']} · {data.metric_label}",
                    legend=heatmap_legend_image(data, width=320, height=64),
                    metadata=tuple(data.metadata_lines()),
                    note="热力图按固定色阶渲染；扫图样本只参与插值，不计入测试点位。",
                )
            )
        except Exception:  # noqa: BLE001 - 单个图层失败不影响其它楼层
            continue
    return pages


def _run_pdf(context: AppContext, project_id: int, floor: str | None, path: Path) -> int:
    project = dict(context.project_service.require_project(project_id))
    query = context.query_service
    aggregate = query.project_aggregate(project_id, floor)
    points = [dict(row) for row in query.point_list(project_id, floor)]
    serving_by_point: dict[int, list[Any]] = {}
    neighbor_by_point: dict[int, list[Any]] = {}
    event_by_point: dict[int, list[Any]] = {}
    voice_by_point: dict[int, list[Any]] = {}
    gnss_by_point: dict[int, list[Any]] = {}
    satellite_by_point: dict[int, list[Any]] = {}
    performance_by_point: dict[int, Any] = {}
    for point in points:
        point_id = int(point["point_id"])
        serving_by_point[point_id] = query.serving_records(point_id)
        neighbor_by_point[point_id] = query.neighbor_records(point_id)
        event_by_point[point_id] = query.point_events(point_id)
        voice_by_point[point_id] = query.voice_calls(point_id)
        performance = query.performance(point_id)
        if performance is not None:
            performance_by_point[point_id] = performance
        gnss = query.point_gnss(point_id)
        gnss_by_point[point_id] = [gnss] if gnss is not None else []
        satellite_by_point[point_id] = query.point_gnss_satellites(point_id)
    heatmaps = _heatmap_pages(context, project_id, floor)
    report = build_detailed_report(
        project=project,
        points=points,
        aggregate=aggregate,
        serving_by_point=serving_by_point,
        neighbor_by_point=neighbor_by_point,
        event_by_point=event_by_point,
        performance_by_point=performance_by_point,
        voice_by_point=voice_by_point,
        gnss_by_point=gnss_by_point,
        satellite_by_point=satellite_by_point,
        heatmaps=heatmaps,
        floor=floor,
    )
    write_pdf_report(path, report.html, report.resources)
    return len(points)


EXPORT_SPECS: tuple[ExportSpec, ...] = (
    _rows_spec(
        "summary",
        "工程与点位",
        "点位汇总 CSV",
        "点位汇总.csv",
        "每个点位一行：状态、RSRP/SINR、Ping、速率、拨测与定位",
        "export_rows",
        export_summary_csv,
    ),
    ExportSpec(
        "pdf",
        "工程与点位",
        "PDF 测试报告",
        "测试报告.pdf",
        "工程概况、点位总览、逐点详情、统计图表与室内热力图附页",
        _run_pdf,
    ),
    _rows_spec(
        "serving",
        "射频明细",
        "服务小区明细 CSV",
        "服务小区明细.csv",
        "每条服务小区采样记录",
        "export_serving_detail",
        export_serving_csv,
    ),
    _rows_spec(
        "neighbor",
        "射频明细",
        "邻区明细 CSV",
        "邻区明细.csv",
        "每条邻区测量记录（含同频/切换候选）",
        "export_neighbor_detail",
        export_neighbor_csv,
    ),
    _rows_spec(
        "event",
        "射频明细",
        "射频事件 CSV",
        "射频事件.csv",
        "弱覆盖、PCI 冲突、切换、掉话等事件",
        "export_event_detail",
        export_event_csv,
    ),
    _rows_spec(
        "gnss",
        "定位与卫星",
        "定位明细 CSV",
        "定位明细.csv",
        "点位最新定位：经纬度、精度、卫星数、CN0",
        "export_gnss_detail",
        export_gnss_csv,
    ),
    _rows_spec(
        "satellite",
        "定位与卫星",
        "卫星明细 CSV",
        "卫星明细.csv",
        "逐颗卫星的星座/编号/CN0/仰角/方位",
        "export_gnss_satellite_detail",
        export_gnss_satellite_csv,
    ),
    _rows_spec(
        "performance",
        "性能与拨测",
        "性能测试 CSV",
        "性能测试.csv",
        "Ping、丢包、上传/下载速率",
        "performance_by_project",
        export_performance_csv,
    ),
    _rows_spec(
        "voice",
        "性能与拨测",
        "语音拨测 CSV",
        "语音拨测.csv",
        "每次拨测的通话时长、MOS 与结果",
        "voice_calls_by_project",
        export_voice_csv,
    ),
)

SPEC_BY_KEY: dict[str, ExportSpec] = {spec.key: spec for spec in EXPORT_SPECS}


def _unique_dir(base: Path, name: str) -> Path:
    """批次目录重名时追加序号，避免覆盖上一次导出。

    English: the timestamp already makes collisions rare; this loop also
    protects two operators exporting the same project in the same second.
    """
    target = base / name
    index = 2
    while target.exists():
        target = base / f"{name}_{index}"
        index += 1
    return target


class ExportCenterDialog(QDialog):
    """勾选导出内容 -> 选择目录 -> 批量导出。"""

    notify = pyqtSignal(str)

    def __init__(
        self,
        context: AppContext,
        project_id: int | None,
        floor: str | None = None,
        *,
        preselected: Iterable[str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self._project_id = int(project_id) if project_id is not None else None
        self._floor = floor
        self._updating_tree = False
        self.exported_dir: Path | None = None
        self.exported_files: list[Path] = []
        self.exported_rows = 0
        self.setWindowTitle("导出中心")
        self.resize(680, 560)
        self._preselected = (
            set(preselected)
            if preselected is not None
            else {spec.key for spec in EXPORT_SPECS}
        )
        self._build_ui()
        self._fill_tree()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("导出中心")
        title.setObjectName("sectionTitle")
        subtitle = QLabel(
            "一次勾选多项导出到同一批次目录；所有数据来自只读查询服务，不会修改采集结果。"
        )
        subtitle.setObjectName("sectionSub")
        subtitle.setWordWrap(True)
        subtitle.setWordWrap(True)
        root.addWidget(title)
        root.addWidget(subtitle)

        project = None
        if self._project_id is not None:
            try:
                project = self.context.project_service.get_project(self._project_id)
            except Exception:  # noqa: BLE001 - 预览失败不阻塞打开导出中心
                project = None
        scope = "请选择工程"
        if project is not None:
            scope = f"{project['project_no']} · {project['site_name']}"
            scope += f" · 楼层 {self._floor}" if self._floor else " · 全工程"
        self.scope_label = QLabel(scope)
        self.scope_label.setObjectName("resultLabel")
        self.scope_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        root.addWidget(self.scope_label)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["导出内容", "说明"])
        self.tree.setRootIsDecorated(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.header().setStretchLastSection(True)
        self.tree.setColumnWidth(0, 220)
        self.tree.itemChanged.connect(self._on_item_changed)
        root.addWidget(self.tree, 1)

        tools = QHBoxLayout()
        tools.setSpacing(8)
        select_all = make_button("全选")
        select_all.clicked.connect(lambda: self._set_all(True))
        select_none = make_button("全不选")
        select_none.clicked.connect(lambda: self._set_all(False))
        tools.addWidget(select_all)
        tools.addWidget(select_none)
        tools.addStretch(1)
        self.count_label = QLabel("")
        self.count_label.setObjectName("cardHint")
        tools.addWidget(self.count_label)
        root.addLayout(tools)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(8)
        dir_row.addWidget(QLabel("导出目录"))
        self.directory_edit = QLineEdit()
        self.directory_edit.setMinimumWidth(360)
        settings = self.context.settings
        start_dir = settings.export_dir() if settings is not None else ""
        self.directory_edit.setText(start_dir or str(Path.home()))
        dir_row.addWidget(self.directory_edit, 1)
        browse = make_button("浏览…")
        browse.clicked.connect(self._browse)
        dir_row.addWidget(browse)
        root.addLayout(dir_row)

        options = QHBoxLayout()
        options.setSpacing(16)
        self.zip_check = QCheckBox("同时打包 ZIP")
        self.open_check = QCheckBox("导出后打开目录")
        self.open_check.setChecked(True)
        options.addWidget(self.zip_check)
        options.addWidget(self.open_check)
        options.addStretch(1)
        root.addLayout(options)

        self.status_label = QLabel("")
        self.status_label.setObjectName("cardHint")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = make_button("取消")
        cancel.clicked.connect(self.reject)
        self.export_btn = make_button("开始导出", primary=True)
        self.export_btn.clicked.connect(self._run)
        buttons.addWidget(cancel)
        buttons.addWidget(self.export_btn)
        root.addLayout(buttons)
        self._update_count()

    def _fill_tree(self) -> None:
        self._updating_tree = True
        try:
            groups: dict[str, QTreeWidgetItem] = {}
            for spec in EXPORT_SPECS:
                parent = groups.get(spec.group)
                if parent is None:
                    parent = QTreeWidgetItem([spec.group, ""])
                    parent.setFlags(
                        parent.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsTristate
                    )
                    parent.setCheckState(0, Qt.Checked)
                    self.tree.addTopLevelItem(parent)
                    groups[spec.group] = parent
                child = QTreeWidgetItem([spec.title, spec.hint])
                child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                child.setData(0, Qt.UserRole, spec.key)
                child.setCheckState(
                    0, Qt.Checked if spec.key in self._preselected else Qt.Unchecked
                )
                child.setToolTip(1, spec.hint)
                parent.addChild(child)
            self.tree.expandAll()
        finally:
            self._updating_tree = False
        self._sync_group_states()
        self._update_count()

    # ------------------------------------------------------------------
    # 勾选联动
    # ------------------------------------------------------------------
    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._updating_tree or column != 0:
            return
        self._updating_tree = True
        try:
            if item.parent() is None:
                state = item.checkState(0)
                for index in range(item.childCount()):
                    item.child(index).setCheckState(0, state)
            else:
                parent = item.parent()
                states = [
                    parent.child(index).checkState(0) for index in range(parent.childCount())
                ]
                if all(state == Qt.Checked for state in states):
                    parent.setCheckState(0, Qt.Checked)
                elif all(state == Qt.Unchecked for state in states):
                    parent.setCheckState(0, Qt.Unchecked)
                else:
                    parent.setCheckState(0, Qt.PartiallyChecked)
        finally:
            self._updating_tree = False
        self._update_count()

    def _sync_group_states(self) -> None:
        self._updating_tree = True
        try:
            for index in range(self.tree.topLevelItemCount()):
                group = self.tree.topLevelItem(index)
                states = [
                    group.child(child).checkState(0) for child in range(group.childCount())
                ]
                if all(state == Qt.Checked for state in states):
                    group.setCheckState(0, Qt.Checked)
                elif all(state == Qt.Unchecked for state in states):
                    group.setCheckState(0, Qt.Unchecked)
                else:
                    group.setCheckState(0, Qt.PartiallyChecked)
        finally:
            self._updating_tree = False

    def _set_all(self, checked: bool) -> None:
        self._updating_tree = True
        try:
            state = Qt.Checked if checked else Qt.Unchecked
            for index in range(self.tree.topLevelItemCount()):
                group = self.tree.topLevelItem(index)
                group.setCheckState(0, state)
                for child in range(group.childCount()):
                    group.child(child).setCheckState(0, state)
        finally:
            self._updating_tree = False
        self._update_count()

    def _selected_specs(self) -> list[ExportSpec]:
        keys: list[str] = []
        for index in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(index)
            for child in range(group.childCount()):
                item = group.child(child)
                if item.checkState(0) == Qt.Checked:
                    key = item.data(0, Qt.UserRole)
                    if key:
                        keys.append(str(key))
        return [SPEC_BY_KEY[key] for key in keys if key in SPEC_BY_KEY]

    def _update_count(self) -> None:
        count = len(self._selected_specs())
        self.count_label.setText(f"已选 {count} / {len(EXPORT_SPECS)} 项")
        self.export_btn.setEnabled(count > 0 and self._project_id is not None)

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def _browse(self) -> None:
        folder = choose_export_directory(self, self.context.settings)
        if folder is not None:
            self.directory_edit.setText(str(folder))

    def _batch_name(self) -> str:
        project = None
        if self._project_id is not None:
            try:
                project = self.context.project_service.get_project(self._project_id)
            except Exception:  # noqa: BLE001
                project = None
        project_no = ""
        if project is not None:
            project_no = str(project["project_no"] or "").strip()
        prefix = safe_filename_component(
            f"{project_no}_测试结果" if project_no else f"工程{self._project_id}_测试结果",
            "测试结果",
        )
        if self._floor:
            prefix += f"_{safe_filename_component(self._floor, '楼层')}"
        return f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    def _run(self) -> None:
        if self._project_id is None:
            show_error(self, "导出中心", "请先选择工程")
            return
        specs = self._selected_specs()
        if not specs:
            show_error(self, "导出中心", "请至少勾选一项导出内容")
            return
        base_text = self.directory_edit.text().strip()
        if not base_text:
            show_error(self, "导出中心", "请选择导出目录")
            return
        base = Path(base_text)
        try:
            base.mkdir(parents=True, exist_ok=True)
            folder = _unique_dir(base, self._batch_name())
            folder.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            show_error(self, "导出中心", f"创建导出目录失败：{exc}")
            return

        settings = self.context.settings
        if settings is not None:
            settings.set_export_dir(base)
            settings.sync()

        # English: a batch is deliberately best-effort. Each spec owns its file,
        # so one broken query does not discard the successfully written ones.
        self.exported_dir = folder
        self.exported_files = []
        self.exported_rows = 0
        errors: list[str] = []
        self.export_btn.setEnabled(False)
        self.status_label.setText("正在导出…")
        try:
            for spec in specs:
                path = folder / spec.filename
                try:
                    rows = spec.run(self.context, self._project_id, self._floor, path)
                except Exception as exc:  # noqa: BLE001 - 单项失败不影响其它项
                    errors.append(f"{spec.title}：{exc}")
                    continue
                self.exported_files.append(path)
                self.exported_rows += int(rows)
        finally:
            self.export_btn.setEnabled(True)

        archive: Path | None = None
        if self.zip_check.isChecked() and self.exported_files:
            archive = folder.parent / f"{folder.name}.zip"
            try:
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as handle:
                    for path in self.exported_files:
                        handle.write(path, arcname=path.name)
            except OSError as exc:
                errors.append(f"打包 ZIP：{exc}")
                archive = None

        if not self.exported_files:
            self.status_label.setText("没有导出任何文件")
            show_error(self, "导出中心", "\n".join(errors) or "没有导出任何文件")
            return

        message = (
            f"已导出 {len(self.exported_files)} 项 / {self.exported_rows} 行：\n{folder}"
        )
        if archive is not None:
            message += f"\nZIP：{archive}"
        if errors:
            message += "\n\n部分失败：\n" + "\n".join(errors)
        self.status_label.setText(message.replace("\n", "  "))
        self.notify.emit(message.replace("\n", "  "))
        if errors:
            show_error(self, "导出中心（部分失败）", message)
        else:
            show_info(self, "导出完成", message)
        if self.open_check.isChecked():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        self.accept()
