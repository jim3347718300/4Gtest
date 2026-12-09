"""地图画布：QGraphicsView 展示平面图 + 可拖动的点位标记。

交互约定（与现场操作习惯一致）：
* 滚轮缩放（以鼠标为中心）、中键拖动画布、双击空白回到「适应窗口」；
* 「标点模式」下左键点空白 = 把下一个未布点放到点击位置；
* 编辑模式下左键拖动标记 = 移动点位，松手后发 ``marker_moved`` 落库；
* 标记坐标对外一律是归一化值 0~1，和图片分辨率无关。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from PyQt5.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTransform,
)
from PyQt5.QtWidgets import (
    QGraphicsEllipseItem,
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
    QWidget,
)

MIN_SCALE = 0.05
MAX_SCALE = 20.0
MARKER_RADIUS = 9.0
ZOOM_STEP = 1.15


@dataclass(frozen=True)
class MarkerVisual:
    """画布上要画的一个点位（颜色按测试状态由页面决定）。"""

    marker_id: int
    label: str
    x_norm: float
    y_norm: float
    color: str = "#2563eb"
    tooltip: str = ""
    is_anchor: bool = False


class MarkerItem(QGraphicsEllipseItem):
    """圆形标记 + 右侧名称；拖动时自动限制在图片范围内。"""

    def __init__(self, visual: MarkerVisual, radius: float = MARKER_RADIUS) -> None:
        super().__init__(-radius, -radius, radius * 2, radius * 2)
        self.marker_id = int(visual.marker_id)
        self.setBrush(QBrush(QColor(visual.color)))
        self.setPen(
            QPen(QColor("#f59e0b"), 3.0)
            if visual.is_anchor
            else QPen(QColor("#ffffff"), 2.0)
        )
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setZValue(10)
        if visual.tooltip:
            self.setToolTip(visual.tooltip)
        self.label_item = QGraphicsSimpleTextItem(visual.label, self)
        font = QFont()
        font.setPointSizeF(7.5)
        self.label_item.setFont(font)
        self.label_item.setBrush(QBrush(QColor("#111827")))
        self.label_item.setAcceptedMouseButtons(Qt.NoButton)
        self.label_item.setPos(radius + 2.0, -self.label_item.boundingRect().height() / 2)

    # 拖动时不要跑出图外（场景矩形 = 图片矩形）
    def itemChange(self, change, value):  # noqa: N802 - Qt 命名
        if change == QGraphicsItem.ItemPositionChange and self.scene() is not None:
            rect = self.scene().sceneRect()
            if rect.isValid() and not rect.isEmpty():
                point = QPointF(value)
                x = min(max(point.x(), rect.left()), rect.right())
                y = min(max(point.y(), rect.top()), rect.bottom())
                if x != point.x() or y != point.y():
                    return QPointF(x, y)
        return super().itemChange(change, value)


class MapCanvas(QGraphicsView):
    """平面图画布（页面只通过信号拿结果，不直接改数据库）。"""

    marker_moved = pyqtSignal(int, float, float)
    marker_clicked = pyqtSignal(int)
    map_clicked = pyqtSignal(float, float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setBackgroundBrush(QBrush(QColor("#f3f4f6")))
        self.setFrameShape(QGraphicsView.NoFrame)
        self.setMinimumSize(320, 240)

        self._image_item: QGraphicsPixmapItem | None = None
        self._image_rect = QRectF()
        self._overlay_item: QGraphicsPixmapItem | None = None
        self._path_item: QGraphicsPathItem | None = None
        self._marker_items: dict[int, MarkerItem] = {}
        self._place_mode = False
        self._edit_mode = True
        self._pressed_marker: MarkerItem | None = None
        self._press_pos = QPointF()
        self._panning = False
        self._pan_origin = None

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def marker_count(self) -> int:
        return len(self._marker_items)

    @property
    def has_image(self) -> bool:
        return self._image_item is not None

    @property
    def place_mode(self) -> bool:
        return self._place_mode

    @property
    def image_rect(self) -> QRectF:
        return QRectF(self._image_rect)

    @property
    def has_overlay(self) -> bool:
        return self._overlay_item is not None

    @property
    def has_path(self) -> bool:
        return self._path_item is not None

    @property
    def selected_marker_id(self) -> int | None:
        """当前选中的标记（页面用来确认「列表选中」和「图上高亮」是否一致）。"""
        for marker_id, item in self._marker_items.items():
            if item.isSelected():
                return int(marker_id)
        return None

    # ------------------------------------------------------------------
    # 平面图
    # ------------------------------------------------------------------
    def set_map(self, image: QImage | None) -> None:
        """设置底图；传 None 表示清空。"""
        self._marker_items.clear()
        self._pressed_marker = None
        self.clear_overlay()
        self.clear_path()
        self._scene.clear()
        self._image_item = None
        self._image_rect = QRectF()
        if image is None or image.isNull():
            self._scene.setSceneRect(QRectF(0, 0, 1, 1))
            return
        pixmap = QPixmap.fromImage(image)
        item = self._scene.addPixmap(pixmap)
        item.setZValue(0)
        item.setTransformationMode(Qt.SmoothTransformation)
        self._image_item = item
        self._image_rect = QRectF(0, 0, pixmap.width(), pixmap.height())
        self._scene.setSceneRect(self._image_rect)
        self.fit_to_window()

    # ------------------------------------------------------------------
    # 热力图叠加 / 轨迹路径
    # ------------------------------------------------------------------
    def set_overlay(self, image: QImage | None, *, opacity: float = 1.0) -> None:
        """设置透明热力图叠加层（z=1，点位标记仍在最上层）。"""
        self.clear_overlay()
        if image is None or image.isNull() or not self.has_image:
            return
        item = QGraphicsPixmapItem(QPixmap.fromImage(image))
        item.setZValue(1)
        item.setTransformationMode(Qt.SmoothTransformation)
        item.setOpacity(max(0.0, min(float(opacity), 1.0)))
        rect = self._image_rect
        if image.width() > 0 and image.height() > 0 and not rect.isEmpty():
            item.setTransform(
                QTransform().scale(
                    rect.width() / image.width(),
                    rect.height() / image.height(),
                )
            )
        self._scene.addItem(item)
        self._overlay_item = item

    def clear_overlay(self) -> None:
        if self._overlay_item is not None:
            if self._overlay_item.scene() is not None:
                self._scene.removeItem(self._overlay_item)
            self._overlay_item = None

    def set_overlay_opacity(self, opacity: float) -> None:
        if self._overlay_item is not None:
            self._overlay_item.setOpacity(max(0.0, min(float(opacity), 1.0)))

    def set_path(
        self,
        points: Iterable[tuple[float, float]],
        *,
        color: str = "#0f766e",
        width: float = 2.0,
    ) -> None:
        """按归一化坐标画一条轨迹折线（z=2）。"""
        self.clear_path()
        if not self.has_image:
            return
        values = list(points)
        if len(values) < 2:
            return
        path = QPainterPath()
        first = self.to_scene(*values[0])
        path.moveTo(first)
        for x_norm, y_norm in values[1:]:
            path.lineTo(self.to_scene(x_norm, y_norm))
        item = QGraphicsPathItem(path)
        item.setZValue(2)
        item.setPen(QPen(QColor(color), float(width), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        self._scene.addItem(item)
        self._path_item = item

    def clear_path(self) -> None:
        if self._path_item is not None:
            if self._path_item.scene() is not None:
                self._scene.removeItem(self._path_item)
            self._path_item = None

    def fit_to_window(self) -> None:
        if self._image_rect.isEmpty():
            return
        self.resetTransform()
        self.fitInView(self._image_rect, Qt.KeepAspectRatio)

    def zoom_by(self, factor: float) -> None:
        if not self.has_image or factor <= 0:
            return
        current = self.transform().m11()
        if current <= 0:
            return
        target = min(max(current * factor, MIN_SCALE), MAX_SCALE)
        applied = target / current
        if abs(applied - 1.0) < 1e-9:
            return
        self.scale(applied, applied)

    def zoom_in(self) -> None:
        self.zoom_by(ZOOM_STEP)

    def zoom_out(self) -> None:
        self.zoom_by(1 / ZOOM_STEP)

    # ------------------------------------------------------------------
    # 标记
    # ------------------------------------------------------------------
    def set_markers(self, markers: Iterable[MarkerVisual]) -> None:
        self.clear_markers()
        if not self.has_image:
            return
        for visual in markers:
            item = MarkerItem(visual)
            item.setPos(self.to_scene(visual.x_norm, visual.y_norm))
            item.setFlag(QGraphicsItem.ItemIsMovable, self._edit_mode)
            self._scene.addItem(item)
            self._marker_items[int(visual.marker_id)] = item

    def clear_markers(self) -> None:
        for item in list(self._marker_items.values()):
            if item.scene() is not None:
                self._scene.removeItem(item)
        self._marker_items.clear()
        self._pressed_marker = None

    def marker_position(self, marker_id: int) -> tuple[float, float] | None:
        item = self._marker_items.get(int(marker_id))
        if item is None:
            return None
        return self.to_norm(item.pos())

    def select_marker(self, marker_id: int) -> bool:
        item = self._marker_items.get(int(marker_id))
        if item is None:
            return False
        self._scene.clearSelection()
        item.setSelected(True)
        return True

    def center_on_marker(self, marker_id: int) -> bool:
        item = self._marker_items.get(int(marker_id))
        if item is None:
            return False
        self.centerOn(item.pos())
        self.select_marker(marker_id)
        return True

    # ------------------------------------------------------------------
    # 坐标换算（归一化 0~1 <-> 场景像素）
    # ------------------------------------------------------------------
    def to_norm(self, scene_pos: QPointF) -> tuple[float, float]:
        rect = self._image_rect
        if rect.isEmpty():
            return 0.0, 0.0
        x = (scene_pos.x() - rect.left()) / rect.width()
        y = (scene_pos.y() - rect.top()) / rect.height()
        return min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)

    def to_scene(self, x_norm: float, y_norm: float) -> QPointF:
        rect = self._image_rect
        return QPointF(
            rect.left() + min(max(float(x_norm), 0.0), 1.0) * rect.width(),
            rect.top() + min(max(float(y_norm), 0.0), 1.0) * rect.height(),
        )

    # ------------------------------------------------------------------
    # 模式
    # ------------------------------------------------------------------
    def set_edit_mode(self, enabled: bool) -> None:
        self._edit_mode = bool(enabled)
        for item in self._marker_items.values():
            item.setFlag(QGraphicsItem.ItemIsMovable, self._edit_mode)

    def set_place_mode(self, enabled: bool) -> None:
        self._place_mode = bool(enabled)
        self.setCursor(Qt.CrossCursor if self._place_mode else Qt.ArrowCursor)

    # ------------------------------------------------------------------
    # 鼠标 / 滚轮
    # ------------------------------------------------------------------
    def wheelEvent(self, event):  # noqa: N802 - Qt 命名
        if not self.has_image:
            return super().wheelEvent(event)
        delta = event.angleDelta().y()
        if delta == 0:
            return
        self.zoom_by(ZOOM_STEP if delta > 0 else 1 / ZOOM_STEP)
        event.accept()

    def mousePressEvent(self, event):  # noqa: N802 - Qt 命名
        if event.button() == Qt.MiddleButton:
            self._panning = True
            self._pan_origin = event.pos()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        if event.button() == Qt.LeftButton:
            item = self._marker_at(event.pos())
            if item is not None:
                self._pressed_marker = item
                self._press_pos = QPointF(item.pos())
                self.marker_clicked.emit(int(item.marker_id))
                if self._edit_mode:
                    super().mousePressEvent(event)
                return
            if self._place_mode and self.has_image:
                self._emit_map_click(self.mapToScene(event.pos()))
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # noqa: N802 - Qt 命名
        if self._panning and self._pan_origin is not None:
            delta = event.pos() - self._pan_origin
            self._pan_origin = event.pos()
            self.horizontalScrollBar().setValue(
                self.horizontalScrollBar().value() - delta.x()
            )
            self.verticalScrollBar().setValue(
                self.verticalScrollBar().value() - delta.y()
            )
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802 - Qt 命名
        if event.button() == Qt.MiddleButton and self._panning:
            self._panning = False
            self._pan_origin = None
            self.setCursor(Qt.CrossCursor if self._place_mode else Qt.ArrowCursor)
            event.accept()
            return
        if event.button() == Qt.LeftButton and self._pressed_marker is not None:
            item = self._pressed_marker
            self._pressed_marker = None
            if self._edit_mode:
                super().mouseReleaseEvent(event)
            if item.pos() != self._press_pos:
                x_norm, y_norm = self.to_norm(item.pos())
                self.marker_moved.emit(int(item.marker_id), x_norm, y_norm)
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):  # noqa: N802 - Qt 命名
        if event.button() == Qt.LeftButton and self._marker_at(event.pos()) is None:
            self.fit_to_window()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _marker_at(self, view_pos):
        item = self.itemAt(view_pos)
        while item is not None and not isinstance(item, MarkerItem):
            item = item.parentItem()
        return item if isinstance(item, MarkerItem) else None

    def _emit_map_click(self, scene_pos: QPointF) -> None:
        if self._image_rect.isEmpty():
            return
        x_norm, y_norm = self.to_norm(scene_pos)
        self.map_clicked.emit(x_norm, y_norm)



