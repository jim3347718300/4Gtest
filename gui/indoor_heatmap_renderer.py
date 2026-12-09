"""室内热力图渲染（QImage / QPainter，不依赖 QWidget.grab）。

* 页面叠加层：透明 QImage，尺寸与平面图一致；
* 导出：可选“底图 + 热力图”或“仅透明热力图”，支持 2× 分辨率；
* 固定色阶来自 ``services.indoor_heatmap_service.METRIC_SPECS``，不同楼层/工程
  之间颜色口径一致，避免“同一颜色代表不同信号”。

English boundary: pure rendering, no database access and no screen capture.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from PyQt5.QtCore import QRectF, Qt
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPen

from services.indoor_heatmap_service import METRIC_SPECS, HeatmapData

DEFAULT_OVERLAY_ALPHA = 165
DEFAULT_EXPORT_ALPHA = 180


def _color_between(start: QColor, end: QColor, ratio: float) -> QColor:
    ratio = max(0.0, min(float(ratio), 1.0))
    return QColor(
        int(round(start.red() + (end.red() - start.red()) * ratio)),
        int(round(start.green() + (end.green() - start.green()) * ratio)),
        int(round(start.blue() + (end.blue() - start.blue()) * ratio)),
    )


def value_color(metric: str, value: float, *, alpha: int = DEFAULT_OVERLAY_ALPHA) -> QColor:
    """把指标值映射到固定色阶（越差越红，越好越绿）。"""
    spec = METRIC_SPECS.get(str(metric))
    if spec is None:
        color = QColor("#94a3b8")
        color.setAlpha(alpha)
        return color
    stops = spec.stops
    number = max(spec.min_value, min(float(value), spec.max_value))
    previous_value, previous_text = stops[0]
    previous = QColor(previous_text)
    for stop_value, stop_text in stops[1:]:
        if number <= stop_value:
            span = stop_value - previous_value
            ratio = 0.0 if span <= 1e-9 else (number - previous_value) / span
            color = _color_between(previous, QColor(stop_text), ratio)
            color.setAlpha(alpha)
            return color
        previous_value, previous = stop_value, QColor(stop_text)
    final = QColor(stops[-1][1])
    final.setAlpha(alpha)
    return final


def heatmap_overlay_image(
    data: HeatmapData,
    *,
    alpha: int = DEFAULT_OVERLAY_ALPHA,
) -> QImage:
    """生成与平面图同尺寸的透明热力图（没有邻居的格子保持透明）。"""
    width = max(1, int(data.image_width))
    height = max(1, int(data.image_height))
    image = QImage(width, height, QImage.Format_ARGB32_Premultiplied)
    image.fill(QColor(0, 0, 0, 0))
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.Antialiasing, False)
        painter.setPen(Qt.NoPen)
        cell_w = width / max(1, data.grid_width)
        cell_h = height / max(1, data.grid_height)
        for row_index, row in enumerate(data.grid):
            for column_index, value in enumerate(row):
                if value is None:
                    continue
                color = value_color(data.metric, value, alpha=alpha)
                painter.fillRect(
                    QRectF(
                        column_index * cell_w,
                        row_index * cell_h,
                        cell_w + 0.6,
                        cell_h + 0.6,
                    ),
                    color,
                )
    finally:
        painter.end()
    return image


def heatmap_legend_image(
    data: HeatmapData,
    *,
    width: int = 300,
    height: int = 54,
) -> QImage:
    """画一条色阶图例（页面用 QLabel.setPixmap 显示）。"""
    width = max(180, int(width))
    height = max(40, int(height))
    image = QImage(width, height, QImage.Format_ARGB32_Premultiplied)
    image.fill(QColor(0, 0, 0, 0))
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.Antialiasing, True)
        font = QFont("Microsoft YaHei UI", 8)
        painter.setFont(font)
        left, right = 8.0, width - 8.0
        bar_top, bar_h = 8.0, 14.0
        spec = METRIC_SPECS.get(data.metric)
        if spec is None:
            return image
        steps = 96
        for index in range(steps):
            ratio = index / max(1, steps - 1)
            value = spec.min_value + ratio * (spec.max_value - spec.min_value)
            color = value_color(data.metric, value, alpha=220)
            painter.fillRect(
                QRectF(left + ratio * (right - left), bar_top, (right - left) / steps + 1.0, bar_h),
                color,
            )
        painter.setPen(QPen(QColor("#334155"), 1.0))
        painter.drawRect(QRectF(left, bar_top, right - left, bar_h))
        painter.setPen(QColor("#475569"))
        painter.drawText(
            QRectF(left, bar_top + bar_h + 3, 80, 18),
            Qt.AlignLeft | Qt.AlignVCenter,
            f"{spec.min_value:g} {spec.unit}",
        )
        painter.drawText(
            QRectF(right - 100, bar_top + bar_h + 3, 100, 18),
            Qt.AlignRight | Qt.AlignVCenter,
            f"{spec.max_value:g} {spec.unit}",
        )
        painter.drawText(
            QRectF(left + 90, bar_top + bar_h + 3, right - left - 180, 18),
            Qt.AlignCenter,
            spec.label,
        )
    finally:
        painter.end()
    return image


def render_combined_image(
    base: QImage | None,
    data: HeatmapData,
    *,
    include_base: bool = True,
    include_markers: bool = True,
    markers: Sequence[tuple[float, float, str]] = (),
    scale: float = 1.0,
    title: str = "",
    metadata: Sequence[str] = (),
    alpha: int = DEFAULT_EXPORT_ALPHA,
) -> QImage:
    """合成导出图。

    ``include_base=False`` 时输出纯透明热力图图层，不画标题/元数据页脚，
    便于用户把热力图叠到自己的图纸上。PNG 文件仍由调用方带完整命名。
    """
    scale = max(0.25, min(float(scale), 4.0))
    source_width = max(1, int(data.image_width))
    source_height = max(1, int(data.image_height))
    target_width = max(1, int(round(source_width * scale)))
    target_height = max(1, int(round(source_height * scale)))
    footer_height = int(round(118 * scale)) if include_base else 0
    canvas = QImage(
        target_width,
        target_height + footer_height,
        QImage.Format_ARGB32_Premultiplied,
    )
    canvas.fill(QColor(0, 0, 0, 0))
    painter = QPainter(canvas)
    try:
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        if include_base:
            painter.fillRect(
                QRectF(0, 0, target_width, target_height),
                QColor("#ffffff"),
            )
            if base is not None and not base.isNull():
                painter.drawImage(
                    QRectF(0, 0, target_width, target_height),
                    base,
                )
        overlay = heatmap_overlay_image(data, alpha=alpha)
        painter.drawImage(
            QRectF(0, 0, target_width, target_height),
            overlay,
        )
        if include_base and include_markers and markers:
            _draw_markers(painter, markers, target_width, target_height, scale)
        if include_base and footer_height > 0:
            _draw_footer(
                painter,
                QRectF(0, target_height, target_width, footer_height),
                title=title,
                metadata=metadata,
                scale=scale,
            )
    finally:
        painter.end()
    return canvas


def _draw_markers(
    painter: QPainter,
    markers: Sequence[tuple[float, float, str]],
    width: int,
    height: int,
    scale: float,
) -> None:
    radius = max(3.0, 4.0 * scale)
    font = QFont("Microsoft YaHei UI", max(6, int(round(7 * scale))))
    painter.setFont(font)
    metrics = QFontMetrics(font)
    for x_norm, y_norm, label in markers:
        x = max(0.0, min(float(x_norm), 1.0)) * width
        y = max(0.0, min(float(y_norm), 1.0)) * height
        painter.setBrush(QColor(255, 255, 255, 220))
        painter.setPen(QPen(QColor("#0f172a"), max(1.0, 1.2 * scale)))
        painter.drawEllipse(QRectF(x - radius, y - radius, radius * 2, radius * 2))
        if label:
            text = metrics.elidedText(str(label), Qt.ElideRight, int(130 * scale))
            painter.setPen(QPen(QColor("#0f172a"), 1.0))
            painter.drawText(
                QRectF(x + radius + 2 * scale, y - 9 * scale, 140 * scale, 18 * scale),
                Qt.AlignLeft | Qt.AlignVCenter,
                text,
            )


def _draw_footer(
    painter: QPainter,
    area: QRectF,
    *,
    title: str,
    metadata: Sequence[str],
    scale: float,
) -> None:
    painter.fillRect(area, QColor(255, 255, 255, 235))
    painter.setPen(QPen(QColor("#cbd5e1"), 1.0))
    painter.drawLine(area.topLeft(), area.topRight())
    font = QFont("Microsoft YaHei UI", max(7, int(round(9 * scale))))
    painter.setFont(font)
    metrics = QFontMetrics(font)
    x = area.left() + 10 * scale
    y = area.top() + 8 * scale
    line_height = metrics.height() + 2 * scale
    if title:
        title_font = QFont("Microsoft YaHei UI", max(8, int(round(11 * scale))), QFont.Bold)
        painter.setFont(title_font)
        painter.setPen(QColor("#0f172a"))
        painter.drawText(
            QRectF(x, y, area.width() - 20 * scale, line_height + 2 * scale),
            Qt.AlignLeft | Qt.AlignVCenter,
            title,
        )
        y += line_height + 3 * scale
        painter.setFont(font)
    painter.setPen(QColor("#475569"))
    for line in metadata:
        painter.drawText(
            QRectF(x, y, area.width() - 20 * scale, line_height),
            Qt.AlignLeft | Qt.AlignVCenter,
            line,
        )
        y += line_height
