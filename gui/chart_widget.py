"""自绘折线图：不依赖 PyQtChart，离线环境下也能画趋势曲线。"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Sequence

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import QColor, QFont, QPainter, QPen
from PyQt5.QtWidgets import QSizePolicy, QWidget

GRID_COLOR = "#e5e7eb"
AXIS_COLOR = "#94a3b8"
TEXT_COLOR = "#475569"


@dataclass
class ChartSeries:
    name: str
    values: Sequence[float | None]
    labels: Sequence[str] = field(default_factory=tuple)
    color: str = "#2563eb"


@dataclass(frozen=True)
class ReferenceLine:
    value: float
    label: str = ""
    color: str = "#dc2626"


class LineChart(QWidget):
    """轻量折线图：自动坐标、断线、参考线、悬停提示。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(320, 220)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)
        self._series: list[ChartSeries] = []
        self._references: list[ReferenceLine] = []
        self._title = ""
        self._unit = ""
        self._empty_text = "暂无数据"
        self._plot_rect = QRectF()
        self._x_positions: list[float] = []

    # ------------------------------------------------------------------
    def clear(self, message: str = "暂无数据") -> None:
        self._series = []
        self._references = []
        self._title = ""
        self._unit = ""
        self._empty_text = message
        self.update()

    def set_series(
        self,
        series: Sequence[ChartSeries],
        *,
        title: str = "",
        unit: str = "",
        references: Sequence[ReferenceLine] = (),
    ) -> None:
        self._series = [item for item in series if item.values]
        self._references = list(references)
        self._title = title
        self._unit = unit
        self._empty_text = "当前筛选条件没有数据"
        self.update()

    # ------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        rect = self.rect().adjusted(1, 1, -1, -1)
        plot = QRectF(
            rect.left() + 58,
            rect.top() + 38,
            rect.width() - 58 - 18,
            rect.height() - 38 - 46,
        )
        self._plot_rect = plot
        self._draw_title(painter, rect)
        values = [
            float(value)
            for item in self._series
            for value in item.values
            if value is not None and not math.isnan(float(value))
        ]
        if not values or plot.width() <= 10 or plot.height() <= 10:
            painter.setPen(QColor(AXIS_COLOR))
            painter.drawText(rect, Qt.AlignCenter, self._empty_text)
            return
        for reference in self._references:
            if not math.isnan(reference.value):
                values.append(float(reference.value))
        low, high = min(values), max(values)
        if high - low < 1e-6:
            low -= 1.0
            high += 1.0
        padding = max(1.0, (high - low) * 0.1)
        low -= padding
        high += padding
        count = max(len(item.values) for item in self._series)
        self._x_positions = self._x_positions_for(plot, count)
        self._draw_grid(painter, plot, low, high)
        self._draw_references(painter, plot, low, high)
        for index, item in enumerate(self._series):
            self._draw_series(painter, plot, item, low, high, index)
        self._draw_x_labels(painter, plot)
        self._draw_legend(painter, rect)

    def _draw_title(self, painter: QPainter, rect: QRectF) -> None:
        font = QFont(self.font())
        font.setBold(True)
        font.setPointSizeF(max(9.0, font.pointSizeF() + 1.0))
        painter.setFont(font)
        painter.setPen(QColor("#0f172a"))
        painter.drawText(
            QRectF(rect.left() + 16, rect.top() + 8, rect.width() - 32, 20),
            Qt.AlignLeft | Qt.AlignVCenter,
            self._title or "趋势曲线",
        )
        painter.setFont(self.font())

    def _draw_grid(self, painter: QPainter, plot: QRectF, low: float, high: float) -> None:
        painter.setPen(QPen(QColor(GRID_COLOR), 1))
        for step in range(5):
            ratio = step / 4.0
            y = plot.top() + plot.height() * ratio
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            value = high - (high - low) * ratio
            painter.setPen(QColor(TEXT_COLOR))
            painter.drawText(
                QRectF(4, y - 9, plot.left() - 10, 18),
                Qt.AlignRight | Qt.AlignVCenter,
                _format_value(value),
            )
            painter.setPen(QPen(QColor(GRID_COLOR), 1))
        painter.setPen(QPen(QColor(AXIS_COLOR), 1))
        painter.drawLine(plot.bottomLeft(), plot.bottomRight())
        painter.drawLine(plot.bottomLeft(), plot.topLeft())
        if self._unit:
            painter.setPen(QColor(AXIS_COLOR))
            painter.drawText(QRectF(plot.left(), plot.top() - 18, 160, 16), Qt.AlignLeft, self._unit)

    def _draw_references(self, painter: QPainter, plot: QRectF, low: float, high: float) -> None:
        for reference in self._references:
            if not low <= reference.value <= high:
                continue
            y = _to_y(reference.value, plot, low, high)
            painter.setPen(QPen(QColor(reference.color), 1, Qt.DashLine))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            if reference.label:
                painter.drawText(
                    QRectF(plot.left() + 4, y - 16, plot.width() - 8, 14),
                    Qt.AlignLeft | Qt.AlignVCenter,
                    reference.label,
                )

    def _draw_series(
        self,
        painter: QPainter,
        plot: QRectF,
        item: ChartSeries,
        low: float,
        high: float,
        index: int,
    ) -> None:
        color = QColor(item.color)
        painter.setPen(QPen(color, 2))
        segment: list[QPointF] = []
        points: list[QPointF] = []
        for position, value in enumerate(item.values):
            if value is None or math.isnan(float(value)) or position >= len(self._x_positions):
                if len(segment) > 1:
                    painter.drawPolyline(*segment)
                segment = []
                continue
            point = QPointF(self._x_positions[position], _to_y(float(value), plot, low, high))
            points.append(point)
            segment.append(point)
        if len(segment) > 1:
            painter.drawPolyline(*segment)
        if len(item.values) <= 120:
            painter.setBrush(color)
            for point in points:
                painter.drawEllipse(point, 2.2, 2.2)
            painter.setBrush(Qt.NoBrush)

    def _draw_x_labels(self, painter: QPainter, plot: QRectF) -> None:
        labels: Sequence[str] = ()
        for item in self._series:
            if item.labels:
                labels = item.labels
                break
        count = len(self._x_positions)
        if count == 0:
            return
        painter.setPen(QColor(TEXT_COLOR))
        step = max(1, math.ceil(count / 6))
        for position in range(0, count, step):
            text = labels[position] if position < len(labels) else str(position + 1)
            if len(text) > 18:
                text = text[-18:]
            rect = QRectF(self._x_positions[position] - 52, plot.bottom() + 8, 104, 30)
            painter.drawText(rect, Qt.AlignHCenter | Qt.AlignTop, text)

    def _draw_legend(self, painter: QPainter, rect: QRectF) -> None:
        if len(self._series) <= 1:
            return
        x = rect.right() - 16
        for item in reversed(self._series):
            painter.setPen(QColor(TEXT_COLOR))
            width = painter.fontMetrics().width(item.name) + 24
            x -= width
            painter.setPen(QPen(QColor(item.color), 3))
            painter.drawLine(QPointF(x, rect.top() + 16), QPointF(x + 14, rect.top() + 16))
            painter.setPen(QColor(TEXT_COLOR))
            painter.drawText(
                QRectF(x + 18, rect.top() + 8, width, 16),
                Qt.AlignLeft | Qt.AlignVCenter,
                item.name,
            )

    # ------------------------------------------------------------------
    def _x_positions_for(self, plot: QRectF, count: int) -> list[float]:
        if count <= 0:
            return []
        if count == 1:
            return [plot.center().x()]
        return [plot.left() + plot.width() * index / (count - 1) for index in range(count)]

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if not self._x_positions or not self._series:
            self.setToolTip("")
            return
        x = event.pos().x()
        index = min(range(len(self._x_positions)), key=lambda i: abs(self._x_positions[i] - x))
        label = ""
        for item in self._series:
            if item.labels and index < len(item.labels):
                label = item.labels[index]
                break
        lines = [label or f"第 {index + 1} 点"]
        for item in self._series:
            value = item.values[index] if index < len(item.values) else None
            lines.append(f"{item.name}: {'—' if value is None else _format_value(float(value))} {self._unit}")
        self.setToolTip("\n".join(lines))
        super().mouseMoveEvent(event)


def _to_y(value: float, plot: QRectF, low: float, high: float) -> float:
    ratio = (value - low) / (high - low) if high != low else 0.5
    return plot.bottom() - plot.height() * ratio


def _format_value(value: float) -> str:
    return f"{value:.1f}" if abs(value) < 100 else f"{value:.0f}"


