"""PDF 报告图表渲染：QPainter 直接画到 QImage，离线环境可用。

报告只依赖 PyQt5，不额外引入 matplotlib / QtChart。所有函数返回白底
``QImage``，由 ``gui.exporters.write_pdf_report`` 注册成 QTextDocument
资源后嵌入 PDF。

约定：
    * 输入值允许 ``None``；折线图断线，柱状图/饼图忽略空值；
    * 坐标轴、文字和颜色在 700~1400 像素宽的图片上都能保持可读；
    * 不访问数据库、不依赖 QWidget，后台线程导出也能安全调用。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Sequence

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPen

FONT_FAMILY = "Microsoft YaHei UI"
TEXT_COLOR = "#1f2937"
MUTED_COLOR = "#64748b"
GRID_COLOR = "#e5e7eb"
AXIS_COLOR = "#94a3b8"
DEFAULT_COLORS = (
    "#2563eb",
    "#dc2626",
    "#16a34a",
    "#d97706",
    "#7c3aed",
    "#0891b2",
    "#db2777",
    "#475569",
)


@dataclass(frozen=True)
class ReportChartSeries:
    """一条折线/柱状系列；``labels`` 通常只在第一条系列上提供。"""

    name: str
    values: Sequence[float | None]
    color: str = "#2563eb"
    labels: Sequence[str] = field(default_factory=tuple)


def _font(size: float, *, bold: bool = False) -> QFont:
    font = QFont(FONT_FAMILY, max(7, int(round(size))))
    font.setBold(bool(bold))
    return font


def _canvas(width: int, height: int) -> tuple[QImage, QPainter]:
    image = QImage(
        max(320, int(width)),
        max(200, int(height)),
        QImage.Format_ARGB32_Premultiplied,
    )
    image.fill(QColor("#ffffff"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)
    return image, painter


def _draw_empty(painter: QPainter, rect: QRectF, text: str) -> None:
    painter.setFont(_font(12))
    painter.setPen(QColor(MUTED_COLOR))
    painter.drawText(rect, Qt.AlignCenter, text or "暂无数据")


def _format_value(value: float, digits: int = 1) -> str:
    if not math.isfinite(float(value)):
        return "—"
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    return f"{value:.{digits}f}"


def _elide(painter: QPainter, text: str, width: float) -> str:
    return QFontMetrics(painter.font()).elidedText(
        str(text), Qt.ElideRight, max(12, int(width))
    )


def _title_block(
    painter: QPainter,
    rect: QRectF,
    title: str,
    subtitle: str,
    *,
    compact: bool = False,
) -> float:
    painter.setFont(_font(12 if compact else 14, bold=True))
    painter.setPen(QColor("#0f172a"))
    painter.drawText(
        QRectF(rect.left() + 16, rect.top() + 8, rect.width() - 32, 24),
        Qt.AlignLeft | Qt.AlignVCenter,
        title or "统计图表",
    )
    painter.setFont(_font(8.5 if compact else 9))
    painter.setPen(QColor(MUTED_COLOR))
    painter.drawText(
        QRectF(rect.left() + 16, rect.top() + 31, rect.width() - 32, 18),
        Qt.AlignLeft | Qt.AlignVCenter,
        subtitle,
    )
    return rect.top() + (54 if compact else 58)


def _draw_grid(
    painter: QPainter,
    plot: QRectF,
    low: float,
    high: float,
    *,
    lines: int = 5,
    digits: int = 1,
) -> None:
    for index in range(lines):
        ratio = index / max(1, lines - 1)
        y = plot.top() + plot.height() * ratio
        painter.setPen(QPen(QColor(GRID_COLOR), 1))
        painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
        painter.setFont(_font(8))
        painter.setPen(QColor(MUTED_COLOR))
        value = high - (high - low) * ratio
        painter.drawText(
            QRectF(plot.left() - 68, y - 10, 60, 20),
            Qt.AlignRight | Qt.AlignVCenter,
            _format_value(value, digits),
        )
    painter.setPen(QPen(QColor(AXIS_COLOR), 1))
    painter.drawLine(plot.bottomLeft(), plot.bottomRight())
    painter.drawLine(plot.bottomLeft(), plot.topLeft())


def render_line_chart(
    series: Sequence[ReportChartSeries],
    *,
    title: str = "",
    subtitle: str = "",
    unit: str = "",
    width: int = 1200,
    height: int = 360,
    reference_lines: Sequence[tuple[float, str, str]] = (),
) -> QImage:
    """折线图：多条系列、断线、参考线，适合逐点 RSRP/SINR 趋势。"""
    image, painter = _canvas(width, height)
    try:
        rect = QRectF(0, 0, image.width(), image.height())
        painter.fillRect(rect, QColor("#ffffff"))
        top = _title_block(painter, rect, title, subtitle, compact=width < 900)
        plot = QRectF(72, top + 12, image.width() - 96, image.height() - top - 62)
        painter.setFont(_font(8))
        if unit:
            painter.setPen(QColor(MUTED_COLOR))
            painter.drawText(
                QRectF(plot.left(), plot.top() - 18, 220, 16),
                Qt.AlignLeft | Qt.AlignVCenter,
                f"单位：{unit}",
            )
        prepared = [
            ReportChartSeries(
                item.name,
                [float(value) if value is not None else None for value in item.values],
                item.color,
                item.labels,
            )
            for item in series
            if item.values
        ]
        values = [
            value
            for item in prepared
            for value in item.values
            if value is not None and math.isfinite(value)
        ]
        if not values:
            _draw_empty(painter, plot, "暂无可用样本")
            return image
        for reference in reference_lines:
            try:
                if math.isfinite(float(reference[0])):
                    values.append(float(reference[0]))
            except (TypeError, ValueError):
                continue
        low, high = min(values), max(values)
        if high - low < 1e-6:
            low -= 1.0
            high += 1.0
        padding = max(1.0, (high - low) * 0.12)
        low -= padding
        high += padding
        _draw_grid(painter, plot, low, high)


        for value, label, color in reference_lines:
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if not low <= number <= high:
                continue
            y = plot.bottom() - plot.height() * (number - low) / (high - low)
            painter.setPen(QPen(QColor(color), 1, Qt.DashLine))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            if label:
                painter.setFont(_font(7.5))
                painter.drawText(
                    QRectF(plot.left() + 4, y - 16, plot.width() - 8, 14),
                    Qt.AlignLeft | Qt.AlignVCenter,
                    label,
                )
        count = max(len(item.values) for item in prepared)
        positions = _x_positions(plot, count)
        labels: Sequence[str] = ()
        for item in prepared:
            if item.labels:
                labels = item.labels
                break
        for index, item in enumerate(prepared):
            color = QColor(item.color or DEFAULT_COLORS[index % len(DEFAULT_COLORS)])
            painter.setPen(QPen(color, max(1.5, image.width() / 700)))
            segment: list[QPointF] = []
            points: list[QPointF] = []
            for position, value in enumerate(item.values):
                if (
                    value is None
                    or not math.isfinite(value)
                    or position >= len(positions)
                ):
                    if len(segment) > 1:
                        painter.drawPolyline(*segment)
                    segment = []
                    continue
                point = QPointF(
                    positions[position],
                    plot.bottom() - plot.height() * (value - low) / (high - low),
                )
                points.append(point)
                segment.append(point)
            if len(segment) > 1:
                painter.drawPolyline(*segment)
            if len(points) <= 80:
                painter.setBrush(color)
                painter.setPen(Qt.NoPen)
                radius = 2.4 if image.width() >= 900 else 1.8
                for point in points:
                    painter.drawEllipse(point, radius, radius)
                painter.setBrush(Qt.NoBrush)
        _draw_line_x_labels(painter, plot, positions, labels)
        _draw_legend(painter, rect, prepared)
        return image
    finally:
        painter.end()



def _x_positions(plot: QRectF, count: int) -> list[float]:
    if count <= 0:
        return []
    if count == 1:
        return [plot.center().x()]
    return [
        plot.left() + plot.width() * index / (count - 1) for index in range(count)
    ]


def _draw_line_x_labels(
    painter: QPainter,
    plot: QRectF,
    positions: Sequence[float],
    labels: Sequence[str],
) -> None:
    if not positions:
        return
    painter.setFont(_font(7.5))
    painter.setPen(QColor(MUTED_COLOR))
    step = max(1, math.ceil(len(positions) / 9))
    width = max(56.0, plot.width() / min(len(positions), 9) - 8)
    for index in range(0, len(positions), step):
        text = labels[index] if index < len(labels) else str(index + 1)
        painter.drawText(
            QRectF(positions[index] - width / 2, plot.bottom() + 7, width, 28),
            Qt.AlignHCenter | Qt.AlignTop,
            _elide(painter, str(text), width),
        )


def _draw_legend(
    painter: QPainter,
    rect: QRectF,
    series: Sequence[ReportChartSeries],
) -> None:
    if len(series) <= 1:
        return
    painter.setFont(_font(8))
    x = rect.right() - 18
    y = rect.top() + 9
    for index, item in reversed(list(enumerate(series))):
        color = QColor(item.color or DEFAULT_COLORS[index % len(DEFAULT_COLORS)])
        text_width = QFontMetrics(painter.font()).width(item.name) + 24
        x -= text_width
        painter.setPen(QPen(color, 3))
        painter.drawLine(QPointF(x, y + 7), QPointF(x + 14, y + 7))
        painter.setPen(QColor(MUTED_COLOR))
        painter.drawText(
            QRectF(x + 18, y, text_width, 16),
            Qt.AlignLeft | Qt.AlignVCenter,
            item.name,
        )


def render_histogram(
    values: Sequence[float | None],
    *,
    title: str = "",
    subtitle: str = "",
    unit: str = "",
    bins: int = 10,
    width: int = 1200,
    height: int = 360,
    color: str = "#3b82f6",
) -> QImage:
    """指标分布直方图；没有样本时显示空状态，不伪造 0。"""
    image, painter = _canvas(width, height)
    try:
        rect = QRectF(0, 0, image.width(), image.height())
        painter.fillRect(rect, QColor("#ffffff"))
        top = _title_block(painter, rect, title, subtitle, compact=width < 900)
        plot = QRectF(72, top + 18, image.width() - 96, image.height() - top - 68)
        numbers = [
            float(value)
            for value in values
            if value is not None and math.isfinite(float(value))
        ]
        if not numbers:
            _draw_empty(painter, plot, "暂无可用样本")
            return image
        bins = max(3, min(int(bins), 24))
        low, high = min(numbers), max(numbers)
        if high - low < 1e-9:
            low -= 0.5
            high += 0.5
        span = high - low
        counts = [0] * bins
        for value in numbers:
            index = int((value - low) / span * bins)
            counts[min(bins - 1, max(0, index))] += 1
        maximum = max(counts) or 1
        upper = maximum * 1.18
        _draw_grid(painter, plot, 0.0, upper, digits=0)
        bar_span = plot.width() / bins
        gap = max(2.0, bar_span * 0.14)
        for index, count in enumerate(counts):
            bar_height = plot.height() * count / upper
            bar = QRectF(
                plot.left() + index * bar_span + gap / 2,
                plot.bottom() - bar_height,
                max(1.0, bar_span - gap),
                max(0.0, bar_height),
            )
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(color))
            painter.drawRect(bar)
            if count:
                painter.setFont(_font(7.5))
                painter.setPen(QColor(MUTED_COLOR))
                painter.drawText(
                    QRectF(bar.left() - 4, bar.top() - 16, bar.width() + 8, 14),
                    Qt.AlignHCenter | Qt.AlignBottom,
                    str(count),
                )
        painter.setFont(_font(7.5))
        painter.setPen(QColor(MUTED_COLOR))
        step = max(1, math.ceil(bins / 8))
        for index in range(0, bins, step):
            start = low + span * index / bins
            end = low + span * (index + 1) / bins
            painter.drawText(
                QRectF(
                    plot.left() + index * bar_span - 8,
                    plot.bottom() + 8,
                    bar_span + 16,
                    30,
                ),
                Qt.AlignHCenter | Qt.AlignTop,
                f"{_format_value(start)}~{_format_value(end)}",
            )
        if unit:
            painter.setPen(QColor(MUTED_COLOR))
            painter.drawText(
                QRectF(plot.left(), plot.top() - 18, 260, 16),
                Qt.AlignLeft | Qt.AlignVCenter,
                f"单位：{unit} · 样本 {len(numbers)}",
            )
        return image
    finally:
        painter.end()


def render_bar_chart(
    labels: Sequence[str],
    values: Sequence[float | None],
    *,
    title: str = "",
    subtitle: str = "",
    unit: str = "",
    width: int = 1200,
    height: int | None = None,
    color: str = "#2563eb",
    value_formatter: Callable[[float], str] | None = None,
) -> QImage:
    """水平柱状图，支持负值（以 0 为基线），适合 RSRP 排名/事件计数。"""
    count = min(len(labels), len(values))
    labels = list(labels)[:count]
    values = list(values)[:count]
    height = height or max(260, 96 + count * 30)
    image, painter = _canvas(width, height)
    try:
        rect = QRectF(0, 0, image.width(), image.height())
        painter.fillRect(rect, QColor("#ffffff"))
        top = _title_block(painter, rect, title, subtitle, compact=width < 900)
        numbers = [
            float(value)
            for value in values
            if value is not None and math.isfinite(float(value))
        ]
        if not numbers or count == 0:
            painter.setFont(_font(10))
            painter.setPen(QColor(MUTED_COLOR))
            painter.drawText(
                QRectF(0, top, image.width(), image.height() - top),
                Qt.AlignCenter,
                "暂无可用样本",
            )
            return image
        label_width = min(260.0, image.width() * 0.32)
        plot = QRectF(
            24 + label_width,
            top + 16,
            image.width() - label_width - 96,
            image.height() - top - 52,
        )
        low = min(0.0, min(numbers))
        high = max(0.0, max(numbers))
        if high - low < 1e-9:
            high = low + 1.0
        zero_x = plot.left() + plot.width() * (0.0 - low) / (high - low)
        painter.setPen(QPen(QColor(AXIS_COLOR), 1))
        painter.drawLine(QPointF(zero_x, plot.top()), QPointF(zero_x, plot.bottom()))
        row_height = plot.height() / max(1, count)
        bar_height = min(18.0, row_height * 0.64)

        for index, (label, value) in enumerate(zip(labels, values)):
            y = plot.top() + index * row_height
            painter.setFont(_font(8))
            painter.setPen(QColor(TEXT_COLOR))
            painter.drawText(
                QRectF(18, y, label_width - 8, row_height),
                Qt.AlignRight | Qt.AlignVCenter,
                _elide(painter, str(label), label_width - 12),
            )
            if value is None or not math.isfinite(float(value)):
                painter.setFont(_font(8))
                painter.setPen(QColor(MUTED_COLOR))
                painter.drawText(
                    QRectF(zero_x + 4, y, 60, row_height),
                    Qt.AlignLeft | Qt.AlignVCenter,
                    "—",
                )
                continue
            number = float(value)
            x = plot.left() + plot.width() * (number - low) / (high - low)
            bar = QRectF(
                min(zero_x, x),
                y + (row_height - bar_height) / 2,
                abs(x - zero_x),
                bar_height,
            )
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(color if number >= 0 else "#dc2626"))
            painter.drawRect(bar)
            text = value_formatter(number) if value_formatter else _format_value(number)
            painter.setFont(_font(8))
            painter.setPen(QColor(TEXT_COLOR))
            if number >= 0:
                painter.drawText(
                    QRectF(
                        min(plot.right() - 84, max(x + 4, zero_x + 4)),
                        y,
                        82,
                        row_height,
                    ),
                    Qt.AlignLeft | Qt.AlignVCenter,
                    text,
                )
            else:
                painter.drawText(
                    QRectF(
                        max(plot.left(), min(x - 86, zero_x - 86)),
                        y,
                        82,
                        row_height,
                    ),
                    Qt.AlignRight | Qt.AlignVCenter,
                    text,
                )
        if unit:
            painter.setFont(_font(8))
            painter.setPen(QColor(MUTED_COLOR))
            painter.drawText(
                QRectF(plot.left(), plot.top() - 18, 260, 16),
                Qt.AlignLeft | Qt.AlignVCenter,
                f"单位：{unit}",
            )
        return image
    finally:
        painter.end()


def render_pie_chart(
    labels: Sequence[str],
    values: Sequence[float | None],
    *,
    title: str = "",
    subtitle: str = "",
    width: int = 700,
    height: int = 340,
) -> QImage:
    """环形图 + 图例，用于状态/事件/拨测结果构成。"""
    image, painter = _canvas(width, height)
    try:
        rect = QRectF(0, 0, image.width(), image.height())
        painter.fillRect(rect, QColor("#ffffff"))
        top = _title_block(painter, rect, title, subtitle, compact=width < 900)
        prepared = [
            (str(label), float(value))
            for label, value in zip(labels, values)
            if value is not None and float(value) > 0
        ]
        total = sum(value for _label, value in prepared)
        if total <= 0:
            _draw_empty(
                painter,
                QRectF(0, top, image.width(), image.height() - top),
                "暂无数据",
            )
            return image
        side = min(rect.width() * 0.46, rect.height() - top - 28)
        pie_rect = QRectF(28, top + 10, side, side)
        start = 90 * 16
        for index, (_label, value) in enumerate(prepared):
            span = int(round(-value / total * 360 * 16))
            painter.setPen(QPen(QColor("#ffffff"), 1))
            painter.setBrush(QColor(DEFAULT_COLORS[index % len(DEFAULT_COLORS)]))
            painter.drawPie(pie_rect, start, span)
            start += span
        inner = pie_rect.adjusted(
            side * 0.28, side * 0.28, -side * 0.28, -side * 0.28
        )
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(inner)
        painter.setFont(_font(10, bold=True))
        painter.setPen(QColor(TEXT_COLOR))
        painter.drawText(inner, Qt.AlignCenter, str(int(total)))
        legend_x = pie_rect.right() + 24
        legend_y = top + 22
        painter.setFont(_font(8.5))
        for index, (label, value) in enumerate(prepared):
            color = QColor(DEFAULT_COLORS[index % len(DEFAULT_COLORS)])
            painter.setPen(Qt.NoPen)
            painter.setBrush(color)
            painter.drawRect(QRectF(legend_x, legend_y + 3, 10, 10))
            painter.setPen(QColor(TEXT_COLOR))
            percent = value / total * 100
            painter.drawText(
                QRectF(legend_x + 18, legend_y, rect.width() - legend_x - 30, 18),
                Qt.AlignLeft | Qt.AlignVCenter,
                f"{label}  {int(value)}（{percent:.1f}%）",
            )
            legend_y += 22
            if legend_y > rect.bottom() - 18:
                break
        return image
    finally:
        painter.end()
