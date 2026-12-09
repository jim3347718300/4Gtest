"""设备连接管理页：ADB 设备列表、实时信号、USB / WiFi 切换、断连告警。"""

from __future__ import annotations

from datetime import datetime

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from collector.device_details import (
    BATTERY_FIELDS,
    HARDWARE_FIELDS,
    SYSTEM_FIELDS,
    DeviceDetails,
)
from gui.context import AppContext
from gui.theme import signal_color
from gui.widgets import (
    Card,
    KeyValueRow,
    ResponsiveSplitter,
    confirm,
    make_button,
    set_table_columns,
    show_error,
    show_info,
)
from gui.workers import TaskRunner
from collector.apk_probe import PHOTO_MIN_VERSION
from services.device_service import ApkSetupResult, DeviceProfile, is_wireless_serial


class DevicePage(QWidget):
    """设备连接管理（自动检测 + 一键连接/断开 + 详情）。"""

    device_selected = pyqtSignal(str)
    profiles_updated = pyqtSignal(object)
    device_lost = pyqtSignal(str)
    scan_failed = pyqtSignal(str)
    apk_failed = pyqtSignal(str)
    notify = pyqtSignal(str)

    SCAN_INTERVAL_MS = 3000

    def __init__(self, context: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page")
        self.context = context
        self.runner = TaskRunner()
        self._profiles: dict[str, DeviceProfile] = {}
        self._selected = ""
        self._scanning = False
        self._suppress_lost = ""
        self._detail: dict[str, KeyValueRow] = {}
        self._info_rows: dict[str, dict[str, KeyValueRow]] = {}
        self._details: dict[str, DeviceDetails] = {}
        self._details_loading: set[str] = set()
        self._details_error: dict[str, str] = {}
        # 每序列号只自动初始化一次；失败后由用户点「初始化手机」重试，避免每 3 秒弹错。
        self._apk_states: dict[str, str] = {}
        self._apk_errors: dict[str, str] = {}
        self._apk_pending: set[str] = set()
        self._apk_handled: set[str] = set()
        self._build_ui()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._load_device_settings()
        self._update_apk_asset_hint()
        self._update_apk_controls()
        if self.context.device_service is None:
            self._show_unavailable()
        else:
            if self.auto_check.isChecked():
                self._timer.start()
            self._initial_timer = QTimer(self)
            self._initial_timer.setSingleShot(True)
            self._initial_timer.timeout.connect(self.refresh)
            self._initial_timer.start(150)

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        title = QLabel("设备连接管理")
        title.setObjectName("sectionTitle")
        subtitle = QLabel("自动检测 ADB 设备；USB / WiFi 一键切换；采集过程中断连会弹窗告警")
        subtitle.setObjectName("sectionSub")
        subtitle.setWordWrap(True)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_box.addWidget(title)
        title_box.addWidget(subtitle)

        self.auto_check = QCheckBox("自动检测")
        self.auto_check.setChecked(True)
        self.auto_check.toggled.connect(self._on_auto_toggled)
        self.auto_apk_check = QCheckBox("自动安装手机端 APK")
        self.auto_apk_check.setChecked(True)
        self.auto_apk_check.setToolTip(
            "新手机授权 USB 调试后，自动安装 apk/ 目录下最新的辅助 APK 并授予权限"
        )
        self.auto_apk_check.toggled.connect(self._on_auto_apk_toggled)
        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(1, 30)
        self.interval_spin.setValue(self.SCAN_INTERVAL_MS // 1000)
        self.interval_spin.setSuffix(" 秒")
        self.interval_spin.setToolTip("自动扫描间隔；保存到 gui.ini，下次启动继续使用")
        self.interval_spin.valueChanged.connect(self._on_interval_changed)
        self.refresh_btn = make_button("立即刷新", primary=True)
        self.refresh_btn.clicked.connect(self.refresh)

        header = QHBoxLayout()
        header.addLayout(title_box, 1)
        header.addWidget(self.auto_check)
        header.addWidget(self.auto_apk_check)
        header.addWidget(self.interval_spin)
        header.addWidget(self.refresh_btn)
        root.addLayout(header)

        list_card = Card("设备列表", "选中一行即可同步到顶部状态栏，并查看完整信号详情")
        self.table = QTableWidget(0, 9)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        set_table_columns(
            self.table,
            ["序列号", "机型", "安卓版本", "运营商", "网络", "信号（RSRP）", "连接", "状态", "手机端 APK"],
            [170, 150, 150, 100, 80, 130, 64, 90, 120],
        )
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        list_card.add(self.table)
        self.scan_label = QLabel("尚未扫描")
        self.scan_label.setObjectName("cardHint")
        list_card.add(self.scan_label)
        root.addWidget(list_card, 3)

        bottom = ResponsiveSplitter(Qt.Horizontal, narrow_below=1200)
        bottom.setChildrenCollapsible(False)
        bottom.setHandleWidth(6)

        self.info_tabs = QTabWidget()
        detail_card = Card("设备详情", "数据口径与采集器一致（dumpsys telephony.registry 主卡）")
        for key, caption in (
            ("serial", "序列号"),
            ("model", "机型"),
            ("android", "安卓版本"),
            ("operator", "当前运营商"),
            ("network", "网络状态"),
            ("rsrp", "RSRP"),
            ("rsrq", "RSRQ"),
            ("sinr", "SINR"),
            ("cell", "PCI / CI"),
            ("band", "频段 / EARFCN"),
            ("neighbor", "邻区数量"),
            ("apk", "手机端 APK"),
            ("remark", "备注"),
        ):
            row = KeyValueRow(caption)
            self._detail[key] = row
            detail_card.add(row)
        self.info_tabs.addTab(detail_card, "实时信号")

        for section, fields in (
            ("硬件", HARDWARE_FIELDS),
            ("电池", BATTERY_FIELDS),
            ("系统", SYSTEM_FIELDS),
        ):
            self.info_tabs.addTab(self._build_info_tab(section, fields), f"{section}信息")

        self.info_stamp = QLabel("选中设备后自动读取")
        self.info_stamp.setObjectName("cardHint")
        self.detail_refresh_btn = make_button(
            "重新读取",
            tooltip="重新执行 getprop / dumpsys battery / df 等只读命令，刷新硬件、电池、系统信息",
        )
        self.detail_refresh_btn.clicked.connect(self._reload_details)
        corner = QWidget()
        corner_layout = QHBoxLayout(corner)
        corner_layout.setContentsMargins(0, 0, 8, 0)
        corner_layout.setSpacing(8)
        corner_layout.addWidget(self.info_stamp)
        corner_layout.addWidget(self.detail_refresh_btn)
        self.info_tabs.setCornerWidget(corner, Qt.TopRightCorner)
        bottom.addWidget(self.info_tabs)
        bottom.setStretchFactor(0, 3)

        action_card = Card("连接管理", "USB 转 WiFi 需要先用数据线连一次手机（adb tcpip）")
        self.apk_btn = make_button(
            "初始化手机（安装 APK）",
            primary=True,
            tooltip="安装 apk/ 目录下最新的辅助 APK，并自动授予定位 / 电话 / 相机权限；已安装时会重装修复",
        )
        self.apk_btn.clicked.connect(self._initialize_apk)
        self.apk_asset_label = QLabel("")
        self.apk_asset_label.setObjectName("cardHint")
        self.apk_asset_label.setWordWrap(True)
        apk_row = QHBoxLayout()
        apk_row.setSpacing(8)
        apk_row.addWidget(self.apk_btn)
        apk_row.addWidget(self.apk_asset_label, 1)
        action_card.add_layout(apk_row)

        self.wifi_edit = QLineEdit()
        self.wifi_edit.setPlaceholderText("WiFi 地址，例如 192.168.1.20:5555")
        self.wifi_connect_btn = make_button("WiFi 连接")
        self.wifi_connect_btn.clicked.connect(self._connect_wifi)
        wifi_row = QHBoxLayout()
        wifi_row.addWidget(self.wifi_edit, 1)
        wifi_row.addWidget(self.wifi_connect_btn)
        action_card.add_layout(wifi_row)

        self.wifi_switch_btn = make_button("USB 转 WiFi", tooltip="adb tcpip -> 读取 wlan0 -> adb connect")
        self.wifi_switch_btn.clicked.connect(self._switch_to_wifi)
        self.disconnect_btn = make_button("断开连接", danger=True)
        self.disconnect_btn.clicked.connect(self._disconnect)
        self.copy_btn = make_button("复制序列号")
        self.copy_btn.clicked.connect(self._copy_serial)
        action_card.add_layout(self._row(self.wifi_switch_btn, self.disconnect_btn, self.copy_btn))

        self.unavailable_label = QLabel("")
        self.unavailable_label.setObjectName("warnLabel")
        self.unavailable_label.setWordWrap(True)
        self.unavailable_label.hide()
        action_card.add(self.unavailable_label)

        hint = QLabel("提示：WiFi 断开用 adb disconnect；USB 直连无法由软件物理断开，请拔掉数据线。")
        hint.setObjectName("cardHint")
        hint.setWordWrap(True)
        action_card.add(hint)
        action_card.body.addStretch(1)
        bottom.addWidget(action_card)
        bottom.setStretchFactor(1, 3)
        root.addWidget(bottom, 2)

    @staticmethod
    def _row(*widgets: QWidget) -> QHBoxLayout:
        layout = QHBoxLayout()
        layout.setSpacing(8)
        for widget in widgets:
            layout.addWidget(widget)
        layout.addStretch(1)
        return layout

    def _build_info_tab(self, section: str, fields: tuple[str, ...]) -> QWidget:
        """硬件 / 电池 / 系统信息页：两列 KeyValueRow，字段顺序与采集器一致。"""
        page = QWidget()
        grid = QGridLayout(page)
        grid.setContentsMargins(12, 12, 12, 12)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(4)
        rows: dict[str, KeyValueRow] = {}
        for index, field in enumerate(fields):
            row = KeyValueRow(field)
            rows[field] = row
            grid.addWidget(row, index // 2, index % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(len(fields) // 2 + 1, 1)
        self._info_rows[section] = rows
        return page

    def _show_unavailable(self) -> None:
        message = self.context.device_error or "未找到 adb 可执行文件"
        self.unavailable_label.setText(f"设备功能不可用：{message}")
        self.unavailable_label.show()
        self.scan_label.setText("adb 不可用，仅能使用工程管理与采样点配置")
        self.refresh_btn.setEnabled(False)
        self.auto_check.setEnabled(False)
        self.interval_spin.setEnabled(False)
        self.wifi_connect_btn.setEnabled(False)
        self.wifi_switch_btn.setEnabled(False)
        self.disconnect_btn.setEnabled(False)
        self.copy_btn.setEnabled(False)
        self.auto_apk_check.setEnabled(False)
        self.apk_btn.setEnabled(False)
        self.detail_refresh_btn.setEnabled(False)
        self.apk_asset_label.setText("adb 不可用，无法初始化手机")

    # ------------------------------------------------------------------
    # 扫描与刷新
    # ------------------------------------------------------------------
    def refresh(self) -> None:
        service = self.context.device_service
        if service is None or self._scanning:
            return
        self._scanning = True
        self.refresh_btn.setEnabled(False)
        self.scan_label.setText("正在扫描设备…")
        self.runner.submit(service.scan, self._on_profiles, self._on_scan_failed, name="scan_devices")

    def _on_scan_failed(self, exc: BaseException) -> None:
        self._scanning = False
        self.refresh_btn.setEnabled(True)
        self.scan_label.setText(f"扫描失败：{exc}")
        self.scan_failed.emit(str(exc))
        self.profiles_updated.emit([])

    def _on_profiles(self, profiles: object) -> None:
        items = list(profiles)  # type: ignore[arg-type]
        self._scanning = False
        self.refresh_btn.setEnabled(True)
        self._profiles = {profile.serial: profile for profile in items}
        online = [profile for profile in items if profile.online]

        if self._selected and self._selected not in self._profiles:
            lost = self._selected
            self._selected = ""
            self.device_selected.emit("")
            if lost != self._suppress_lost:
                self.device_lost.emit(lost)
            self._suppress_lost = ""
        if not self._selected and online:
            self._selected = online[0].serial
            self.device_selected.emit(self._selected)

        self._auto_install_apks(online)
        self._fill_table(items)
        self._update_detail(self._profiles.get(self._selected))
        self._ensure_details(self._selected)
        self._update_apk_controls()
        stamp = datetime.now().strftime("%H:%M:%S")
        self.scan_label.setText(
            f"最后扫描 {stamp} · 在线 {len(online)} 台 / 共 {len(items)} 台"
        )
        self.profiles_updated.emit(items)

    def _fill_table(self, profiles: list[DeviceProfile]) -> None:
        self.table.blockSignals(True)
        self.table.setRowCount(len(profiles))
        for row, profile in enumerate(profiles):
            values = [
                profile.serial,
                profile.label,
                profile.android_text,
                profile.operator or "—",
                profile.network_type or "—",
                profile.rsrp_text,
                profile.link_label,
                profile.state_label,
                self._apk_states.get(profile.serial, "—"),
            ]
            for column, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                if column == 0:
                    item.setData(Qt.UserRole, profile.serial)
                if not profile.online:
                    item.setForeground(QColor("#9ca3af"))
                elif column == 5 and profile.signal is not None and profile.signal.rsrp is not None:
                    item.setForeground(QColor(signal_color(profile.signal.quality[1])))
                elif column == 8:
                    if self._apk_errors.get(profile.serial):
                        item.setForeground(QColor("#b91c1c"))
                    elif str(text) == "已就绪":
                        item.setForeground(QColor("#15803d"))
                    elif str(text) == "版本过低":
                        item.setForeground(QColor("#b45309"))
                    item.setToolTip(self._apk_errors.get(profile.serial, ""))
                self.table.setItem(row, column, item)
        self.table.blockSignals(False)
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.data(Qt.UserRole) == self._selected:
                self.table.selectRow(row)
                break

    def _update_detail(self, profile: DeviceProfile | None) -> None:
        self.detail_refresh_btn.setEnabled(profile is not None)
        if profile is None:
            for row in self._detail.values():
                row.set_value("—")
            self._render_details("")
            return
        signal = profile.signal
        values = {
            "serial": profile.serial,
            "model": profile.label,
            "android": profile.android_text,
            "operator": profile.operator or "—",
            "network": profile.network_text,
            "rsrp": "—" if signal is None or signal.rsrp is None else f"{signal.rsrp:g} dBm（{signal.quality[0]}）",
            "rsrq": "—" if signal is None or signal.rsrq is None else f"{signal.rsrq:g} dB",
            "sinr": "—" if signal is None or signal.sinr is None else f"{signal.sinr:g} dB",
            "cell": "—" if signal is None else f"PCI {signal.pci if signal.pci is not None else '—'} / CI {signal.ci if signal.ci is not None else '—'}",
            "band": "—" if signal is None else f"{signal.band or '—'} / {signal.earfcn if signal.earfcn is not None else '—'}",
            "neighbor": "—" if signal is None else str(signal.neighbor_count),
            "apk": self._apk_states.get(profile.serial, "待检测"),
            "remark": profile.error or ("在线" if profile.online else profile.state_label),
        }
        apk_error = self._apk_errors.get(profile.serial, "")
        if apk_error:
            values["apk"] = f"{values['apk']}（{apk_error}）"
        for key, text in values.items():
            color = None
            if key == "rsrp" and signal is not None:
                color = signal_color(signal.quality[1])
            elif key == "remark" and profile.error:
                color = "#b91c1c"
            elif key == "apk" and apk_error:
                color = "#b91c1c"
            helper = self._detail.get(key)
            if helper is not None:
                helper.set_value(text, color)

    # ------------------------------------------------------------------
    # 硬件 / 电池 / 系统信息（collector.device_details）
    # ------------------------------------------------------------------
    def _ensure_details(self, serial: str, *, force: bool = False) -> None:
        """选中设备后按需读取一次；同一序列号缓存，避免 3 秒轮询反复跑 adb。"""
        if not serial:
            return
        if not force and (serial in self._details or serial in self._details_loading):
            self._render_details(serial)
            return
        if not force and serial in self._details_error:
            # 失败后不随 3 秒轮询自动重试，避免反复弹错；用户点「重新读取」再试
            self._render_details(serial)
            return
        service = self.context.device_service
        if service is None:
            return
        self._details_loading.add(serial)
        self._details_error.pop(serial, None)
        self._render_details(serial)
        self._set_info_stamp("正在读取硬件 / 电池 / 系统信息…")
        self.runner.submit(
            lambda target=serial: service.details(target),
            lambda result, target=serial: self._on_details(target, result),
            lambda exc, target=serial: self._on_details_failed(target, exc),
            name=f"details_{serial}",
        )

    def _on_details(self, serial: str, result: object) -> None:
        self._details_loading.discard(serial)
        if not isinstance(result, DeviceDetails):
            self._on_details_failed(serial, RuntimeError(f"未知的设备信息：{result!r}"))
            return
        self._details[serial] = result
        self._details_error.pop(serial, None)
        if self._selected == serial:
            self._render_details(serial)
            self._set_info_stamp(f"{result.captured_at} · {serial}")

    def _on_details_failed(self, serial: str, exc: BaseException) -> None:
        self._details_loading.discard(serial)
        self._details.pop(serial, None)
        self._details_error[serial] = str(exc)
        if self._selected == serial:
            self._render_details(serial)
            self._set_info_stamp(f"读取失败：{exc}", error=True)
        self.notify.emit(f"{serial} 设备信息读取失败：{exc}")

    def _reload_details(self) -> None:
        service = self.context.device_service
        serial = self._require_selected(service)
        if serial is None:
            return
        self._ensure_details(serial, force=True)

    def _set_info_stamp(self, text: str, *, error: bool = False) -> None:
        self.info_stamp.setText(text or "—")
        self.info_stamp.setStyleSheet("color:#b91c1c;" if error else "")

    def _render_details(self, serial: str) -> None:
        details = self._details.get(serial)
        error = self._details_error.get(serial, "")
        for section, rows in self._info_rows.items():
            for field, row in rows.items():
                value = details.value(section, field) if details is not None else "—"
                row.set_value(value, "#9ca3af" if value in ("", "—") else None)
        if details is None:
            if error:
                self._set_info_stamp(f"读取失败：{error}", error=True)
            elif serial in self._details_loading:
                self._set_info_stamp("正在读取硬件 / 电池 / 系统信息…")
            else:
                self._set_info_stamp("选中设备后自动读取")

    # ------------------------------------------------------------------
    # 选择 / 自动检测
    # ------------------------------------------------------------------
    def _on_selection_changed(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        item = self.table.item(row, 0)
        serial = "" if item is None else str(item.data(Qt.UserRole) or item.text())
        if not serial or serial == self._selected:
            return
        self._selected = serial
        self.device_selected.emit(serial)
        self._update_detail(self._profiles.get(serial))
        self._ensure_details(serial)
        self._update_apk_controls()

    def _load_device_settings(self) -> None:
        settings = self.context.settings
        data = settings.device() if settings is not None else {}
        interval_s = self.SCAN_INTERVAL_MS // 1000
        auto = True
        auto_apk = True
        try:
            if data.get("interval_ms"):
                interval_s = max(1, min(30, int(data["interval_ms"]) // 1000))
            if "auto" in data:
                auto = bool(data["auto"])
            if "apk_auto" in data:
                auto_apk = bool(data["apk_auto"])
        except (TypeError, ValueError):
            pass
        self.interval_spin.blockSignals(True)
        self.interval_spin.setValue(interval_s)
        self.interval_spin.blockSignals(False)
        self.auto_check.blockSignals(True)
        self.auto_check.setChecked(auto)
        self.auto_check.blockSignals(False)
        self.auto_apk_check.blockSignals(True)
        self.auto_apk_check.setChecked(auto_apk)
        self.auto_apk_check.blockSignals(False)
        self._timer.setInterval(interval_s * 1000)

    def _save_device_settings(self) -> None:
        settings = self.context.settings
        if settings is not None:
            settings.save_device(
                {
                    "interval_ms": self.interval_spin.value() * 1000,
                    "auto": self.auto_check.isChecked(),
                    "apk_auto": self.auto_apk_check.isChecked(),
                }
            )
            settings.sync()

    def _on_auto_toggled(self, checked: bool) -> None:
        self._save_device_settings()
        if checked:
            self._timer.start()
            self.refresh()
        else:
            self._timer.stop()

    def _on_interval_changed(self, seconds: int) -> None:
        self._timer.setInterval(max(1, int(seconds)) * 1000)
        self._save_device_settings()

    def _on_auto_apk_toggled(self, checked: bool) -> None:
        self._save_device_settings()
        if checked and self.context.device_service is not None:
            self._auto_install_apks([item for item in self._profiles.values() if item.online])
            self._fill_table(list(self._profiles.values()))
            self._update_detail(self._profiles.get(self._selected))
            self._update_apk_controls()

    # ------------------------------------------------------------------
    # 手机端 APK 初始化
    # ------------------------------------------------------------------
    def _update_apk_asset_hint(self) -> None:
        service = self.context.device_service
        if service is None:
            self.apk_asset_label.setText("adb 不可用，无法初始化手机")
            self.apk_asset_label.setToolTip("")
            return
        if not service.use_apk:
            self.apk_asset_label.setText("辅助 APK 已通过 FG_USE_APK=0 / --no-apk 关闭")
            self.apk_asset_label.setToolTip("")
            return
        path = service.local_apk_path()
        if path is None:
            base = service.local_apk_dir or "apk/"
            self.apk_asset_label.setText(f"未找到本地 APK：请先构建后放到 {base}")
            self.apk_asset_label.setToolTip(str(base))
            return
        if not path.is_file():
            self.apk_asset_label.setText(f"APK 文件不存在：{path.name}")
            self.apk_asset_label.setToolTip(str(path))
            return
        try:
            size_kb = path.stat().st_size / 1024.0
            self.apk_asset_label.setText(f"本地 APK：{path.name}（{size_kb:.1f} KB）")
        except OSError:
            self.apk_asset_label.setText(f"本地 APK：{path.name}")
        self.apk_asset_label.setToolTip(str(path))

    def _apk_state_text(self, result: ApkSetupResult) -> str:
        status = result.status
        if status.ready:
            # 1.0.0 只上报小区：ready 只代表权限/定位开关没问题，不能显示成「已就绪」
            return "已就绪" if status.supports_gnss else "版本过低"
        if not status.installed:
            return "未安装"
        if status.location_mode == 0:
            return "需开定位"
        if status.missing_permissions:
            return "缺权限"
        return "已安装"

    def _auto_install_apks(self, online: list[DeviceProfile]) -> None:
        """新在线设备各自动初始化一次；同一序列号不会因 3 秒轮询重复安装。"""
        service = self.context.device_service
        if service is None or not self.auto_apk_check.isChecked() or not online:
            return
        if not service.use_apk:
            for profile in online:
                self._apk_states.setdefault(profile.serial, "配置已关闭")
            return
        if not service.apk_available:
            for profile in online:
                if profile.serial not in self._apk_states:
                    self._apk_states[profile.serial] = "未找到 APK"
                    self._apk_errors[profile.serial] = "请先构建 apk/app/build/outputs/apk/debug/app-debug.apk"
            return
        for profile in online:
            serial = profile.serial
            if serial in self._apk_handled or serial in self._apk_pending:
                continue
            self._apk_handled.add(serial)
            self._apk_pending.add(serial)
            self._apk_states[serial] = "安装中…"
            self._apk_errors.pop(serial, None)
            self.runner.submit(
                lambda target=serial: service.initialize_apk(target),
                lambda result, target=serial: self._on_apk_done(target, result),
                lambda exc, target=serial: self._on_apk_failed(target, exc),
                name=f"apk_init_{serial}",
            )

    def _initialize_apk(self) -> None:
        service = self.context.device_service
        serial = self._require_selected(service)
        if service is None or serial is None:
            return
        if serial in self._apk_pending:
            show_info(self, "初始化手机", f"{serial} 正在安装 APK，请稍候…")
            return
        if not service.apk_available:
            path = service.local_apk_path()
            show_error(
                self,
                "初始化手机",
                f"未找到可安装的 APK：{path or service.local_apk_dir or 'apk/'}\n"
                "请先执行 apk\\gradlew.bat assembleDebug 构建手机端 APK。",
            )
            return
        self._apk_handled.add(serial)
        self._apk_pending.add(serial)
        self._apk_states[serial] = "安装中…"
        self._apk_errors.pop(serial, None)
        self._fill_table(list(self._profiles.values()))
        self._update_detail(self._profiles.get(serial))
        self._update_apk_controls()
        self.notify.emit(f"正在初始化手机 {serial}：安装 APK 并授权…")
        self.runner.submit(
            lambda: service.initialize_apk(serial, force=True),
            lambda result, target=serial: self._on_apk_done(target, result),
            lambda exc, target=serial: self._on_apk_failed(target, exc),
            name=f"apk_init_manual_{serial}",
        )

    def _on_apk_done(self, serial: str, result: object) -> None:
        self._apk_pending.discard(serial)
        if not isinstance(result, ApkSetupResult):
            self._on_apk_failed(serial, RuntimeError(f"未知的初始化结果：{result!r}"))
            return
        state = self._apk_state_text(result)
        self._apk_states[serial] = state
        if result.ready and result.status.supports_gnss:
            self._apk_errors.pop(serial, None)
        elif result.ready:
            self._apk_errors[serial] = (
                f"APK v{result.status.version or '?'} 版本过低：只上报小区、不采集 GPS 坐标，"
                f"请点「初始化手机」升级到 apk/ 目录里的 {PHOTO_MIN_VERSION}"
            )
        else:
            self._apk_errors[serial] = result.status.reason or result.message
        self._refresh_apk_views(serial)
        self.notify.emit(f"{serial}：{result.message}")

    def _on_apk_failed(self, serial: str, exc: BaseException) -> None:
        self._apk_pending.discard(serial)
        self._apk_states[serial] = "安装失败"
        self._apk_errors[serial] = str(exc)
        self._refresh_apk_views(serial)
        message = f"{serial} 初始化失败：{exc}"
        self.notify.emit(message)
        self.apk_failed.emit(message)

    def _refresh_apk_views(self, serial: str) -> None:
        self._fill_table(list(self._profiles.values()))
        if self._selected == serial:
            self._update_detail(self._profiles.get(serial))
        self._update_apk_controls()

    def _update_apk_controls(self) -> None:
        service = self.context.device_service
        profile = self._profiles.get(self._selected)
        can_run = (
            service is not None
            and service.use_apk
            and profile is not None
            and profile.online
            and self._selected not in self._apk_pending
        )
        self.apk_btn.setEnabled(bool(can_run))
        self.auto_apk_check.setEnabled(service is not None and service.use_apk)

    # ------------------------------------------------------------------
    # 连接 / 断开
    # ------------------------------------------------------------------
    def _connect_wifi(self) -> None:
        service = self.context.device_service
        if service is None:
            return
        endpoint = self.wifi_edit.text().strip()
        if not endpoint:
            show_error(self, "WiFi 连接", "请先输入手机的 WiFi 地址，例如 192.168.1.20:5555")
            return
        self.wifi_connect_btn.setEnabled(False)
        self.runner.submit(
            lambda: service.connect_wireless(endpoint),
            self._on_wifi_connected,
            self._on_action_error,
            name="connect_wifi",
        )

    def _on_wifi_connected(self, message: object) -> None:
        self.wifi_connect_btn.setEnabled(True)
        show_info(self, "WiFi 连接", message)
        self.notify.emit(str(message))
        self.refresh()

    def _switch_to_wifi(self) -> None:
        service = self.context.device_service
        serial = self._require_selected(service)
        if service is None or serial is None:
            return
        if ":" in serial:
            show_info(self, "USB 转 WiFi", "当前已经是 WiFi 连接，无需再次切换")
            return
        if not confirm(
            self,
            "USB 转 WiFi",
            f"将把 {serial} 切换为 WiFi 调试（adb tcpip 5555）。\n"
            "切换成功后可以拔掉数据线继续测试，确定继续？",
        ):
            return
        self.wifi_switch_btn.setEnabled(False)
        self.runner.submit(
            lambda: service.enable_wireless(serial),
            self._on_wifi_switched,
            self._on_action_error,
            name="enable_wireless",
        )

    def _on_wifi_switched(self, endpoint: object) -> None:
        self.wifi_switch_btn.setEnabled(True)
        serial = getattr(endpoint, "serial", str(endpoint))
        self._selected = serial
        self.device_selected.emit(serial)
        show_info(self, "USB 转 WiFi", f"已切换到 WiFi：{serial}\n现在可以拔掉 USB 数据线继续测试。")
        self.notify.emit(f"设备已切换到 WiFi：{serial}")
        self.refresh()

    def _disconnect(self) -> None:
        service = self.context.device_service
        serial = self._require_selected(service)
        if service is None or serial is None:
            return
        if not confirm(self, "断开连接", f"确定要断开设备 {serial} 吗？", danger=True):
            return
        # 主动断开 WiFi 后设备会从列表消失，属预期行为，下一次扫描不再弹断连告警
        self._suppress_lost = serial if is_wireless_serial(serial) else ""
        self.disconnect_btn.setEnabled(False)
        self.runner.submit(
            lambda: service.disconnect(serial),
            self._on_disconnected,
            self._on_action_error,
            name="disconnect",
        )

    def _on_disconnected(self, message: object) -> None:
        self.disconnect_btn.setEnabled(True)
        show_info(self, "断开连接", message)
        self.notify.emit(str(message))
        self.refresh()

    def _copy_serial(self) -> None:
        serial = self._require_selected(self.context.device_service)
        if serial is None:
            return
        from PyQt5.QtWidgets import QApplication

        QApplication.clipboard().setText(serial)
        self.notify.emit(f"序列号已复制：{serial}")

    def _require_selected(self, service) -> str | None:
        if service is None:
            return None
        if not self._selected:
            show_error(self, "设备连接", "请先在设备列表中选中一台设备")
            return None
        return self._selected

    def _on_action_error(self, exc: BaseException) -> None:
        for button in (self.wifi_connect_btn, self.wifi_switch_btn, self.disconnect_btn):
            button.setEnabled(True)
        self._suppress_lost = ""
        show_error(self, "设备操作失败", exc)
        self.notify.emit(f"设备操作失败：{exc}")

    # ------------------------------------------------------------------
    # 对外
    # ------------------------------------------------------------------
    @property
    def selected_serial(self) -> str:
        return self._selected

    def current_device_text(self) -> str:
        profile = self._profiles.get(self._selected)
        if profile is None:
            return ""
        return f"{profile.label}（{profile.serial}）"

    def stop(self) -> None:
        self._timer.stop()
        initial = getattr(self, "_initial_timer", None)
        if initial is not None:
            initial.stop()
        self.runner.wait(3000)


