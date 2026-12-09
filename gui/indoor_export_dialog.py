"""室内热力图导出对话框：批量 PNG + 多页 PDF。

* 图层树默认只勾选当前图层，可勾选总体/频段/小区/基站中的任意组合；
* 输出“底图 + 热力图”或“仅透明热力图”，后者适合叠到用户自己的图纸；
* 原生分辨率 / 2× 放大；PNG 文件名带工程、楼层、图层、指标和时间；
* 所有渲染走 ``QImage`` / ``QPainter``，不调用 ``QWidget.grab()``。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from PyQt5.QtCore import QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QFont, QImage, QPageLayout, QPageSize, QPainter, QPdfWriter
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QRadioButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from gui.context import AppContext
from gui.export_paths import choose_export_directory, default_export_dir
from gui.exporters import safe_filename_component
from gui.indoor_heatmap_renderer import render_combined_image
from gui.widgets import make_button, show_error
from gui.workers import TaskRunner


class IndoorExportDialog(QDialog):
    """选择图层与格式，后台批量导出。"""

    notify = pyqtSignal(str)

    def __init__(
        self,
        context: AppContext,
        project_id: int,
        map_id: int,
        *,
        current_layer: str = "all",
        metric: str = "rsrp",
        include_scan: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self._project_id = int(project_id)
        self._map_id = int(map_id)
        self._current_layer = str(current_layer or "all")
        self._metric = str(metric or "rsrp")
        self._include_scan = bool(include_scan)
        self.runner = TaskRunner()
        self.exported_dir: Path | None = None
        self.exported_files: list[Path] = []
        self._busy = False
        self.setWindowTitle("导出室内热力图")
        self.resize(720, 620)
        self._load_scope()
        self._build_ui()
        self._fill_tree()
        self._update_summary()

    # ------------------------------------------------------------------
    # 数据 / 界面
    # ------------------------------------------------------------------
    def _load_scope(self) -> None:
        self.project = self.context.project_service.require_project(self._project_id)
        layer = self.context.map_service.layer_dao.get_meta(self._map_id)
        if layer is None:
            raise ValueError(f"平面图不存在：map_id={self._map_id}")
        self.layer = layer
        self.base_image = None
        try:
            payload = self.context.map_service.load_map_image(self._map_id)
            self.base_image = self._decode_image(payload.data)
        except Exception:
            # 无底图时仍允许导出透明热力图；完整视图由渲染器白底兜底。
            self.base_image = None
        self.layers = list(
            self.context.indoor_heatmap_service.list_layers(
                self._project_id,
                self._map_id,
                include_scan=self._include_scan,
            )
        )

    @staticmethod
    def _decode_image(data: bytes) -> QImage:
        from gui.map_image import qimage_from_bytes

        return qimage_from_bytes(data)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)
        title = QLabel("导出室内热力图")
        title.setObjectName("sectionTitle")
        subtitle = QLabel(
            "可一次导出多个图层：每个图层一张 PNG，并汇总成一份多页 PDF；"
            "数据只读，不会修改采集结果。"
        )
        subtitle.setObjectName("sectionSub")
        subtitle.setWordWrap(True)
        root.addWidget(title)
        root.addWidget(subtitle)

        self.scope_label = QLabel("")
        self.scope_label.setObjectName("resultLabel")
        self.scope_label.setWordWrap(True)
        root.addWidget(self.scope_label)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["图层", "样本 / 点位"])
        self.tree.setAlternatingRowColors(True)
        self.tree.header().setStretchLastSection(True)
        self.tree.setColumnWidth(0, 430)
        self.tree.itemChanged.connect(lambda _item, _column: self._update_summary())
        root.addWidget(self.tree, 1)

        select_row = QHBoxLayout()
        select_row.setSpacing(6)
        select_all = make_button("全选")
        select_all.clicked.connect(lambda: self._set_all(True))
        select_none = make_button("清空")
        select_none.clicked.connect(lambda: self._set_all(False))
        select_row.addWidget(select_all)
        select_row.addWidget(select_none)
        select_row.addStretch(1)
        self.selected_label = QLabel("")
        self.selected_label.setObjectName("cardHint")
        select_row.addWidget(self.selected_label)
        root.addLayout(select_row)

        options = QHBoxLayout()
        options.setSpacing(8)
        self.base_radio = QRadioButton("底图 + 热力图")
        self.base_radio.setChecked(True)
        self.overlay_radio = QRadioButton("仅透明热力图")
        options.addWidget(self.base_radio)
        options.addWidget(self.overlay_radio)
        self.marker_check = QCheckBox("标注点位名称")
        self.marker_check.setChecked(True)
        options.addWidget(self.marker_check)
        self.scan_check = QCheckBox("包含扫图采样（非点位）")
        self.scan_check.setChecked(self._include_scan)
        self.scan_check.setToolTip("扫图样本只参与热力图插值，不计入测试点位")
        self.scan_check.toggled.connect(self._on_scan_toggled)
        options.addWidget(self.scan_check)
        options.addWidget(QLabel("分辨率"))
        self.scale_combo = QComboBox()
        self.scale_combo.addItem("原始分辨率", 1.0)
        self.scale_combo.addItem("2× 放大", 2.0)
        options.addWidget(self.scale_combo)
        root.addLayout(options)

        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        path_row.addWidget(QLabel("导出目录"))
        self.directory_edit = QLineEdit(str(default_export_dir(self.context.settings)))
        path_row.addWidget(self.directory_edit, 1)
        browse_btn = make_button("浏览…")
        browse_btn.clicked.connect(self._browse_directory)
        path_row.addWidget(browse_btn)
        root.addLayout(path_row)

        self.status_label = QLabel("选择图层后点「开始导出」")
        self.status_label.setObjectName("cardHint")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        root.addWidget(self.progress)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        self.export_btn = make_button("开始导出", primary=True)
        self.export_btn.clicked.connect(self._run)
        buttons.addButton(self.export_btn, QDialogButtonBox.ActionRole)
        root.addWidget(buttons)

    def _fill_tree(self, selected_keys: set[str] | None = None) -> None:
        groups: dict[str, QTreeWidgetItem] = {}
        order = ("总体", "频段", "小区", "基站")
        for layer in self.layers:
            group = groups.get(layer.kind_label)
            if group is None:
                group = QTreeWidgetItem([layer.kind_label, ""])
                group.setFlags(Qt.ItemIsEnabled)
                self.tree.addTopLevelItem(group)
                groups[layer.kind_label] = group
            summary = f"{layer.sample_count} / {layer.point_count}"
            if layer.scan_count:
                summary += f"（扫图 {layer.scan_count}）"
            item = QTreeWidgetItem([layer.label, summary])
            item.setData(0, Qt.UserRole, layer.key)
            item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            if selected_keys is None:
                checked = layer.key == self._current_layer
            else:
                checked = layer.key in selected_keys
            item.setCheckState(0, Qt.Checked if checked else Qt.Unchecked)
            group.addChild(item)
        for name in order:
            group = groups.get(name)
            if group is not None:
                group.setExpanded(True)
        if not self.layers:
            self.export_btn.setEnabled(False)
        elif not self._selected_keys():
            for row in range(self.tree.topLevelItemCount()):
                group = self.tree.topLevelItem(row)
                if group.childCount():
                    group.child(0).setCheckState(0, Qt.Checked)
                    break

    def _on_scan_toggled(self, checked: bool) -> None:
        """切换是否包含扫图后重建图层树，避免留下只有扫图数据的图层。"""
        selected = set(self._selected_keys())
        self._include_scan = bool(checked)
        try:
            self.layers = list(
                self.context.indoor_heatmap_service.list_layers(
                    self._project_id,
                    self._map_id,
                    include_scan=self._include_scan,
                )
            )
        except Exception as exc:  # noqa: BLE001
            self.status_label.setText(f"刷新图层失败：{exc}")
            return
        self.tree.clear()
        self._fill_tree(selected_keys=selected)
        self._update_summary()

    def _set_all(self, checked: bool) -> None:
        for row in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(row)
            for index in range(group.childCount()):
                group.child(index).setCheckState(0, Qt.Checked if checked else Qt.Unchecked)

    def _selected_keys(self) -> list[str]:
        keys: list[str] = []
        for row in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(row)
            for index in range(group.childCount()):
                item = group.child(index)
                if item.checkState(0) == Qt.Checked:
                    key = item.data(0, Qt.UserRole)
                    if key:
                        keys.append(str(key))
        return keys

    def _update_summary(self) -> None:
        project_no = str(self.project["project_no"] or "")
        site = str(self.project["site_name"] or "")
        floor = str(self.layer["floor"] or "")
        self.scope_label.setText(
            f"{project_no} · {site} · {floor} · {self.layer['layer_name']}"
        )
        self.selected_label.setText(f"已选 {len(self._selected_keys())} 个图层")

    def _browse_directory(self) -> None:
        path = choose_export_directory(self, self.context.settings)
        if path is not None:
            self.directory_edit.setText(str(path))

    # ------------------------------------------------------------------
    # 导出
    # ------------------------------------------------------------------
    def _run(self) -> None:
        keys = self._selected_keys()
        if not keys:
            show_error(self, "导出室内热力图", "请至少勾选一个图层")
            return
        if self._busy:
            return
        directory_text = self.directory_edit.text().strip()
        if not directory_text:
            show_error(self, "导出室内热力图", "请选择导出目录")
            return
        directory = Path(directory_text).expanduser()
        self._busy = True
        self.export_btn.setEnabled(False)
        self.progress.setValue(5)
        self.status_label.setText("正在后台生成热力图…")
        include_base = self.base_radio.isChecked()
        include_markers = self.marker_check.isChecked()
        include_scan = self.scan_check.isChecked()
        scale = float(self.scale_combo.currentData() or 1.0)
        self.runner.submit(
            lambda: self._export_job(
                keys,
                directory,
                include_base=include_base,
                include_markers=include_markers,
                include_scan=include_scan,
                scale=scale,
                selected_count=len(keys),
            ),
            self._on_done,
            self._on_error,
            name="indoor-heatmap-export",
        )

    def _export_job(
        self,
        keys: list[str],
        directory: Path,
        *,
        include_base: bool,
        include_markers: bool,
        include_scan: bool,
        scale: float,
        selected_count: int,
    ) -> tuple[Path, list[Path], int]:
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        batch = directory / f"室内热力图_{stamp}"
        index = 2
        while batch.exists():
            batch = directory / f"室内热力图_{stamp}_{index}"
            index += 1
        batch.mkdir(parents=True, exist_ok=False)
        marker_values = [
            (float(row["x_norm"]), float(row["y_norm"]), str(row["point_name"]))
            for row in self.context.map_service.markers(self._map_id)
        ]
        files: list[Path] = []
        pdf_pages: list[tuple[QImage, str]] = []
        for key in keys:
            data = self.context.indoor_heatmap_service.build_heatmap(
                self._project_id,
                self._map_id,
                key,
                self._metric,
                include_scan=include_scan,
            )
            title = self._title(data)
            metadata = self._metadata(data, stamp, selected_count)
            full = render_combined_image(
                self.base_image,
                data,
                include_base=True,
                include_markers=include_markers,
                markers=marker_values,
                scale=scale,
                title=title,
                metadata=metadata,
            )
            output = render_combined_image(
                self.base_image,
                data,
                include_base=include_base,
                include_markers=include_markers,
                markers=marker_values,
                scale=scale,
                title=title,
                metadata=metadata,
            )
            filename = self._filename(data, stamp) + ".png"
            target = batch / filename
            if not output.save(str(target), "PNG"):
                raise OSError(f"PNG 保存失败：{target}")
            files.append(target)
            pdf_pages.append((full, title))
        pdf_path = batch / "室内热力图.pdf"
        self._write_pdf(pdf_path, pdf_pages, stamp)
        files.append(pdf_path)
        return batch, files, len(keys)

    def _on_done(self, result: Any) -> None:
        self._busy = False
        self.export_btn.setEnabled(True)
        self.progress.setValue(100)
        try:
            batch, files, count = result
        except (TypeError, ValueError):
            self.status_label.setText("导出完成，但结果格式异常")
            return
        self.exported_dir = Path(batch)
        self.exported_files = [Path(path) for path in files]
        self.status_label.setText(
            f"已导出 {count} 个图层、{len(self.exported_files)} 个文件：{self.exported_dir}"
        )
        self.notify.emit(f"室内热力图已导出：{self.exported_dir}")

    def _on_error(self, exc: BaseException) -> None:
        self._busy = False
        self.export_btn.setEnabled(True)
        self.progress.setValue(0)
        self.status_label.setText(f"导出失败：{exc}")
        show_error(self, "导出室内热力图", exc)

    def _title(self, data: Any) -> str:
        return (
            f"{self.project['project_no']} · {self.project['site_name']} · "
            f"{self.layer['floor']} · {data.layer_label} · {data.metric_label}"
        )

    def _metadata(self, data: Any, stamp: str, selected_count: int) -> list[str]:
        lines = list(data.metadata_lines())
        lines.append(f"导出时间：{stamp} · 图层数量：{selected_count}")
        return lines

    def _filename(self, data: Any, stamp: str) -> str:
        parts = (
            safe_filename_component(self.project["project_no"], "工程", 32),
            safe_filename_component(self.project["site_name"], "站点", 32),
            safe_filename_component(self.layer["floor"], "楼层", 16),
            safe_filename_component(data.layer_label, "图层", 32),
            safe_filename_component(data.metric_label, "指标", 16),
            stamp,
        )
        return "_".join(str(part).strip() for part in parts if str(part).strip())

    @staticmethod
    def _write_pdf(
        path: Path,
        pages: list[tuple[QImage, str]],
        stamp: str,
    ) -> None:
        if not pages:
            raise ValueError("没有可写入 PDF 的图层")
        writer = QPdfWriter(str(path))
        writer.setPageSize(QPageSize(QPageSize.A4))
        writer.setPageOrientation(QPageLayout.Landscape)
        writer.setResolution(150)
        painter = QPainter(writer)
        try:
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            for index, (image, title) in enumerate(pages):
                if index:
                    writer.newPage()
                page = QRectF(0, 0, writer.width(), writer.height())
                margin = max(16.0, page.width() * 0.035)
                painter.setFont(QFont("Microsoft YaHei UI", 10, QFont.Bold))
                painter.setPen(Qt.black)
                painter.drawText(
                    QRectF(margin, margin * 0.45, page.width() - margin * 2, margin),
                    Qt.AlignLeft | Qt.AlignVCenter,
                    title,
                )
                target = page.adjusted(margin, margin * 1.6, -margin, -margin * 0.8)
                scaled = image.size().scaled(target.size().toSize(), Qt.KeepAspectRatio)
                x = target.left() + (target.width() - scaled.width()) / 2
                y = target.top() + (target.height() - scaled.height()) / 2
                painter.drawImage(
                    QRectF(x, y, scaled.width(), scaled.height()),
                    image,
                )
                painter.setFont(QFont("Microsoft YaHei UI", 7))
                painter.setPen(Qt.gray)
                painter.drawText(
                    QRectF(
                        margin,
                        page.height() - margin * 0.7,
                        page.width() - margin * 2,
                        margin * 0.5,
                    ),
                    Qt.AlignRight | Qt.AlignVCenter,
                    f"{stamp} · 第 {index + 1}/{len(pages)} 页",
                )
        finally:
            painter.end()
        if not path.is_file() or path.stat().st_size == 0:
            raise OSError(f"PDF 未生成或文件为空：{path}")
