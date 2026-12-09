"""通用界面控件：卡片、指标块、顶部常驻设备状态栏、提示封装。"""

from __future__ import annotations

from typing import Iterable

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from gui.theme import signal_color
from services.device_service import DeviceProfile, SignalSnapshot


# ---------------------------------------------------------------------------
# 基础控件
# ---------------------------------------------------------------------------
def make_button(
    text: str,
    *,
    primary: bool = False,
    danger: bool = False,
    tooltip: str = "",
) -> QPushButton:
    button = QPushButton(text)
    button.setCursor(Qt.PointingHandCursor)
    button.setProperty("primary", "true" if primary else "false")
    button.setProperty("danger", "true" if danger else "false")
    if tooltip:
        button.setToolTip(tooltip)
    return button


class ResponsiveSplitter(QSplitter):
    """窄窗口自动由横排切竖排，避免 14 寸 1080P 上出现整页横向滚动。"""

    def __init__(
        self,
        orientation=Qt.Horizontal,
        *,
        narrow_below: int = 1100,
        narrow_orientation=Qt.Vertical,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(orientation, parent)
        self._preferred_orientation = orientation
        self._narrow_orientation = narrow_orientation
        self._narrow_below = int(narrow_below)
        self._switching_orientation = False

    def _apply_responsive_orientation(self, width: int | None = None) -> None:
        if self._switching_orientation:
            return
        available = self.width() if width is None else int(width)
        target = (
            self._narrow_orientation
            if available < self._narrow_below
            else self._preferred_orientation
        )
        if target == self.orientation():
            return
        self._switching_orientation = True
        try:
            sizes = self.sizes()
            self.setOrientation(target)
            if sizes:
                self.setSizes(sizes)
        finally:
            self._switching_orientation = False

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self._apply_responsive_orientation(event.size().width())

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        self._apply_responsive_orientation()


class Card(QFrame):
    """白底圆角卡片，标题 + 内容区（界面里所有分区都用它）。"""

    def __init__(self, title: str = "", hint: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("card")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)
        if title:
            header = QHBoxLayout()
            header.setSpacing(8)
            title_label = QLabel(title)
            title_label.setObjectName("cardTitle")
            header.addWidget(title_label)
            if hint:
                hint_label = QLabel(hint)
                hint_label.setObjectName("cardHint")
                hint_label.setWordWrap(True)
                header.addWidget(hint_label, 1)
            else:
                header.addStretch(1)
            outer.addLayout(header)
        self.body = QVBoxLayout()
        self.body.setSpacing(8)
        outer.addLayout(self.body, 1)

    def add(self, widget: QWidget) -> QWidget:
        self.body.addWidget(widget)
        return widget

    def add_layout(self, layout) -> None:
        self.body.addLayout(layout)


class MetricChip(QFrame):
    """状态栏上的一个小指标块（标题 + 数值）。"""

    def __init__(self, caption: str, *, min_width: int = 84, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("metricChip")
        self.setMinimumWidth(min_width)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 4, 10, 4)
        layout.setSpacing(0)
        self.caption = QLabel(caption)
        self.caption.setObjectName("chipCaption")
        self.value = QLabel("—")
        self.value.setObjectName("chipValue")
        layout.addWidget(self.caption)
        layout.addWidget(self.value)

    def set_value(self, text: str, color: str | None = None) -> None:
        self.value.setText(text or "—")
        self.value.setStyleSheet(f"color: {color};" if color else "")


class KeyValueRow(QWidget):
    """详情面板的一行：灰色标题 + 深色数值（可复制）。"""

    def __init__(self, caption: str, value: str = "—", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(8)
        self.caption = QLabel(caption)
        self.caption.setMinimumWidth(76)
        self.caption.setStyleSheet("color:#6b7280;")
        self.value = QLabel(value)
        self.value.setWordWrap(True)
        self.value.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.caption)
        layout.addWidget(self.value, 1)

    def set_value(self, text: str, color: str | None = None) -> None:
        self.value.setText(text if text else "—")
        self.value.setStyleSheet(f"color:{color};" if color else "")


def clear_table(table: QTableWidget) -> None:
    table.setRowCount(0)


def format_coord(latitude: object, longitude: object) -> str:
    """经纬度固定 6 位小数（约 0.1m 分辨率），缺失时显示 — 而不是 0,0。"""
    if latitude is None or longitude is None:
        return "—"
    try:
        return f"{float(latitude):.6f}, {float(longitude):.6f}"
    except (TypeError, ValueError):
        return "—"


def select_row_by_data(table: QTableWidget, column: int, value: object) -> int:
    """按某列 UserRole 值选中行，返回行号（找不到返回 -1）。"""
    for row in range(table.rowCount()):
        item = table.item(row, column)
        if item is not None and item.data(Qt.UserRole) == value:
            table.selectRow(row)
            return row
    return -1


def show_error(parent: QWidget | None, title: str, message: object) -> None:
    QMessageBox.critical(parent, title, str(message))


def show_info(parent: QWidget | None, title: str, message: object) -> None:
    QMessageBox.information(parent, title, str(message))


def confirm(parent: QWidget | None, title: str, text: str, *, danger: bool = False) -> bool:
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setIcon(QMessageBox.Warning if danger else QMessageBox.Question)
    box.setText(text)
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
    box.setDefaultButton(QMessageBox.No)
    return box.exec_() == QMessageBox.Yes


def horizontal(*widgets: QWidget, spacing: int = 8, stretch_at: int | None = None) -> QWidget:
    """把若干控件横排成一个容器（表单工具行用）。"""
    host = QWidget()
    layout = QHBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    for index, widget in enumerate(widgets):
        if stretch_at is not None and index == stretch_at:
            layout.addStretch(1)
        layout.addWidget(widget)
    return host


def stretch_row(*widgets: QWidget, spacing: int = 8) -> QHBoxLayout:
    layout = QHBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    for widget in widgets:
        layout.addWidget(widget)
    layout.addStretch(1)
    return layout


# ---------------------------------------------------------------------------
# 顶部常驻设备状态栏
# ---------------------------------------------------------------------------
class DeviceStatusBar(QFrame):
    """主窗口顶部的常驻设备状态栏：设备 + 运营商/制式 + 实时核心指标。

    无论切到哪个功能页都显示，数据由 DeviceService 的后台轮询推送。

    English: this widget is a passive view. It accepts already-validated
    snapshots/coordinates and performs no database or adb access. Keeping that
    rule lets several pages push data here without ownership conflicts.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("deviceStatusBar")
        self._location_source = ""
        self.setFixedHeight(88)
        root = QHBoxLayout(self)
        root.setContentsMargins(16, 7, 16, 7)
        root.setSpacing(10)

        # 左：指示灯 + 设备 + 连接方式/状态
        left = QVBoxLayout()
        left.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.led = QLabel("●")
        self.led.setObjectName("statusLed")
        self.led.setStyleSheet(f"color:{signal_color(0)};")
        self.device_label = QLabel("未选择设备")
        self.device_label.setObjectName("statusDevice")
        self.link_label = QLabel("—")
        self.link_label.setObjectName("statusMeta")
        self.state_label = QLabel("")
        self.state_label.setObjectName("statusMeta")
        title_row.addWidget(self.led)
        title_row.addWidget(self.device_label)
        title_row.addWidget(self.link_label)
        title_row.addWidget(self.state_label)
        title_row.addStretch(1)
        self.context_label = QLabel("未选择工程 · 未选择点位")
        self.context_label.setObjectName("statusContext")
        self.detail_label = QLabel("请到「设备连接」页选择一台设备")
        self.detail_label.setObjectName("statusMeta")
        left.addLayout(title_row)
        left.addWidget(self.context_label)
        left.addWidget(self.detail_label)
        root.addLayout(left, 1)

        # 中：运营商 / 制式 / 频段+PCI（合并） / 位置
        self.operator_chip = MetricChip("运营商", min_width=96)
        self.network_chip = MetricChip("网络制式", min_width=76)
        self.band_chip = MetricChip("频段 / PCI", min_width=108)
        self.location_chip = MetricChip("位置", min_width=166)
        for chip in (
            self.operator_chip,
            self.network_chip,
            self.band_chip,
            self.location_chip,
        ):
            root.addWidget(chip)

        # 右：核心信号
        self.rsrp_chip = MetricChip("RSRP", min_width=112)
        self.rsrq_chip = MetricChip("RSRQ", min_width=88)
        self.sinr_chip = MetricChip("SINR", min_width=88)
        for chip in (self.rsrp_chip, self.rsrq_chip, self.sinr_chip):
            root.addWidget(chip)

        right = QVBoxLayout()
        right.setSpacing(2)
        right.setAlignment(Qt.AlignRight)
        self.time_label = QLabel("--:--:--")
        self.time_label.setObjectName("statusTime")
        self.time_label.setAlignment(Qt.AlignRight)
        right.addWidget(self.time_label)
        self.source_label = QLabel("等待采样")
        self.source_label.setObjectName("statusTime")
        self.source_label.setAlignment(Qt.AlignRight)
        right.addWidget(self.source_label)
        root.addLayout(right)

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------
    def set_idle(self, text: str = "未选择设备") -> None:
        self.led.setStyleSheet(f"color:{signal_color(0)};")
        self.device_label.setText(text)
        self.link_label.setText("—")
        self.state_label.setText("")
        self.detail_label.setText("请到「设备连接」页选择一台设备")
        for chip in (
            self.operator_chip, self.network_chip, self.band_chip,
            self.location_chip, self.rsrp_chip, self.rsrq_chip, self.sinr_chip,
        ):
            chip.set_value("—")
        self._location_source = ""
        self.rsrp_chip.caption.setText("RSRP")
        self.time_label.setText("--:--:--")
        self.source_label.setText("等待采样")

    def set_context(self, text: str) -> None:
        """顶部第二行：工程编号 / 站点 / 楼层 / 当前点位。"""
        self.context_label.setText(str(text or "未选择工程 · 未选择点位"))

    def set_gnss(self, gnss: object | None) -> None:
        """顶部位置块：只显示有效定位，缺失或 0,0 一律显示 —。

        English: GNSS objects come from different layers (APK/registry/test
        fixtures), so this method uses duck typing. ``0,0`` is treated as the
        "no fix" sentinel used by several Android vendors.
        """
        latitude = getattr(gnss, "latitude", None)
        longitude = getattr(gnss, "longitude", None)
        has_fix = bool(getattr(gnss, "has_fix", False))
        zero = True
        try:
            zero = abs(float(latitude)) < 1e-7 and abs(float(longitude)) < 1e-7
        except (TypeError, ValueError):
            zero = True
        if not has_fix or latitude is None or longitude is None or zero:
            self._location_source = ""
            self.location_chip.set_value("—")
            self.location_chip.setToolTip("当前没有有效卫星定位（室内 / 未开定位 / APK 未上报）")
            return
        self._location_source = "live"
        self.location_chip.set_value(format_coord(latitude, longitude))
        detail = [
            f"定位：{getattr(gnss, 'provider', '') or '—'}",
            f"精度 {getattr(gnss, 'accuracy_text', '—')}",
            f"卫星 {getattr(gnss, 'satellite_text', '—')}",
        ]
        source = str(getattr(gnss, "source", "") or "")
        if source:
            detail.append(f"来源 {source}")
        self.location_chip.setToolTip(" · ".join(detail))

    def set_coordinate(
        self,
        latitude: object,
        longitude: object,
        *,
        note: str = "",
    ) -> None:
        """显示已入库的点位坐标（没有有效坐标时不覆盖当前实时位置）。

        English: ``_location_source`` records who owns the chip. A stored point
        coordinate must never overwrite a live GNSS fix; ``clear_point_location``
        only clears values that were written by this method.
        """
        if latitude is None or longitude is None:
            return
        try:
            if abs(float(latitude)) < 1e-7 and abs(float(longitude)) < 1e-7:
                return
        except (TypeError, ValueError):
            return
        self._location_source = "point"
        self.location_chip.set_value(format_coord(latitude, longitude))
        self.location_chip.setToolTip(note or "最近一次入库的点位定位")

    def clear_point_location(self) -> None:
        """当前点位没有坐标时，清掉上一点位留下的「已入库定位」；不覆盖实时值。"""
        if self._location_source != "point":
            return
        self._location_source = ""
        self.location_chip.set_value("—")
        self.location_chip.setToolTip("当前点位没有入库定位，等待实时卫星定位")

    def set_error(self, message: str) -> None:
        self.led.setStyleSheet(f"color:{signal_color(1)};")
        self.state_label.setText("异常")
        self.detail_label.setText(message)
        self.source_label.setText("采集通道异常")

    def set_profile(self, profile: DeviceProfile) -> None:
        signal = profile.signal
        level = signal.quality[1] if signal is not None else 0
        self.led.setStyleSheet(f"color:{signal_color(level)};")
        self.device_label.setText(profile.label)
        self.link_label.setText(f"[{profile.link_label}]")
        self.state_label.setText(profile.state_label if profile.online else f"· {profile.state_label}")
        detail = profile.serial
        if profile.android:
            detail += f" · {profile.android_text}"
        if signal is not None and signal.neighbor_count:
            detail += f" · 邻区 {signal.neighbor_count} 个"
        if profile.error:
            detail += f" · {profile.error}"
        self.detail_label.setText(detail)

        self.operator_chip.set_value(profile.operator or "—")
        self.network_chip.set_value(profile.network_type or "—")
        # English: band and PCI share one chip to keep the top bar compact.
        # Either half may be missing on masked Android 13+ devices.
        band = signal.band if signal and signal.band else ""
        pci = "" if signal is None or signal.pci is None else str(signal.pci)
        band_pci = " · ".join(part for part in (band, pci) if part)
        self.band_chip.set_value(band_pci or "—")
        self._set_signal(signal)

    def _set_signal(self, signal: SignalSnapshot | None) -> None:
        if signal is None:
            for chip in (self.rsrp_chip, self.rsrq_chip, self.sinr_chip):
                chip.set_value("—")
            self.rsrp_chip.caption.setText("RSRP")
            self.time_label.setText("--:--:--")
            self.source_label.setText("无信号数据")
            return
        text, level = signal.quality
        color = signal_color(level)
        self.rsrp_chip.set_value(
            "—" if signal.rsrp is None else f"{signal.rsrp:g} dBm",
            color if signal.rsrp is not None else None,
        )
        self.rsrp_chip.caption.setText(f"RSRP · {text}")
        self.rsrq_chip.set_value("—" if signal.rsrq is None else f"{signal.rsrq:g} dB")
        self.sinr_chip.set_value("—" if signal.sinr is None else f"{signal.sinr:g} dB")
        self.time_label.setText(signal.captured_at[-8:])
        self.source_label.setText("在线" if signal.in_service is not False else "脱网")


def set_table_columns(table: QTableWidget, headers: Iterable[str], widths: Iterable[int] = ()) -> None:
    """统一设置表头与列宽（最后一列自适应）。"""
    names = list(headers)
    table.setColumnCount(len(names))
    table.setHorizontalHeaderLabels(names)
    for index, width in enumerate(widths):
        if index < len(names) and width > 0:
            table.setColumnWidth(index, int(width))
    table.horizontalHeader().setStretchLastSection(True)


