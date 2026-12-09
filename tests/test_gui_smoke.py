"""GUI 冒烟测试：offscreen 模式构建主窗口、三个页面联动（无显示器也可运行）。

PyQt5 未安装时自动跳过；只验证「界面能装配 + 服务层数据能正确显示」，
不模拟鼠标点击（避免依赖弹窗）。业务规则由 services 层单测覆盖。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:  # pragma: no cover - 环境相关
    from PyQt5.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    QApplication = None  # type: ignore[assignment]

from collector.adb_client import AdbClient
from collector.config import CollectorConfig
from collector.parsers.cellinfo_json import GnssFix, GnssSatelliteInfo
from db.dao.performance_dao import PerformanceDAO
from db.dao.voice_call_dao import VoiceCallDAO
from db.models import now_text
from gui.context import build_context
from gui.main_window import MainWindow
from gui.settings import GuiSettings
from services.device_service import DeviceService
from services.monitor_service import LiveNeighbor, LiveSnapshot
from services.point_template_service import TemplateSet
from tests.collector_fixtures import (
    DEVICES_TEXT,
    FakeRunner,
    load_fixture,
)
from tests.db_base import DatabaseTestCase
from tests.map_fixtures import make_png


@unittest.skipUnless(QApplication is not None, "PyQt5 未安装，跳过 GUI 冒烟测试")
class GuiSmokeTest(DatabaseTestCase):
    app: "QApplication"
    window: MainWindow

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.app = QApplication.instance() or QApplication([])  # type: ignore[misc]

    def setUp(self) -> None:
        super().setUp()
        runner = FakeRunner(
            registry_text=load_fixture("registry_lte_open.txt"),
            props_text=load_fixture("getprop_vivo_v2309a.txt"),
            devices_text=DEVICES_TEXT,
            apk_installed=True,  # 设备页会自动初始化 APK，冒烟测试里直接视为已就绪
        )
        device_service = DeviceService(AdbClient(Path("adb.exe"), runner=runner))
        context = build_context(
            self.db,
            CollectorConfig(db_path=self.db_path),
            device_service=device_service,
            settings=GuiSettings(Path(self._tmp_dir.name) / "gui.ini"),
        )
        self.context = context
        self.window = MainWindow(context)
        self.window.show()

    def tearDown(self) -> None:
        self.window.close()
        self.app.processEvents()
        super().tearDown()

    # ------------------------------------------------------------------
    def test_project_and_points_pages_show_data(self) -> None:
        pid = self.create_project("P-001")
        self.context.point_service.initialize(pid, ["1F", "2F"], TemplateSet())
        self.window.project_page.refresh()
        self.assertEqual(self.window.project_page.table.rowCount(), 1)
        self.assertIn("工程 1 个", self.window.project_page.db_info_label.text())
        self.assertIn("点位 24 个", self.window.project_page.db_info_label.text())

        self.window.point_page.set_project(pid)
        self.assertEqual(self.window.point_page.point_table.rowCount(), 24)
        self.assertGreaterEqual(self.window.point_page.floor_table.rowCount(), 2)
        self.assertEqual(self.window.point_page.tpl_table.rowCount(), 12)
        self.assertTrue(self.window.point_page.init_btn.isEnabled())
        self.assertIn("将写入", self.window.point_page.preview_label.text())

    def test_device_scan_updates_status_bar(self) -> None:
        self.window.device_page.refresh()
        self.window.device_page.runner.wait(5000)
        self.app.processEvents()
        self.window.device_page.runner.wait(5000)  # 扫描回调里提交的 APK 自动初始化任务
        self.app.processEvents()
        self.assertEqual(self.window.device_page.table.rowCount(), 1)
        self.assertIn("V2309A", self.window.device_status.device_label.text())
        self.assertEqual(self.window.device_status.operator_chip.value.text(), "中国联通")
        self.assertIn("dBm", self.window.device_status.rsrp_chip.value.text())
        self.assertIn("在线", self.window.device_page.scan_label.text())
        self.assertEqual(self.window.device_page.table.columnCount(), 9)
        self.assertTrue(self.window.device_page.auto_apk_check.isChecked())
        apk_item = self.window.device_page.table.item(0, 8)
        self.assertIsNotNone(apk_item)
        assert apk_item is not None
        self.assertEqual(apk_item.text(), "已就绪")

    def test_floor_rule_and_navigation(self) -> None:
        pid = self.create_project("P-002")
        self.window.point_page.set_project(pid)
        self.window.point_page._apply_rule()
        expected = {floor.name for floor in self.window.point_page._plan.selected}
        self.assertEqual(self.window.point_page._checked, expected)
        self.window._switch_page(2)
        self.assertEqual(self.window.stack.currentIndex(), 2)
        self.assertTrue(self.window.nav_buttons[2].isChecked())

    def test_invalid_project_input_shows_guard(self) -> None:
        # 未选择工程时不能批量初始化
        self.window.point_page._project_id = None
        self.window.point_page._update_preview()
        self.assertFalse(self.window.point_page.init_btn.isEnabled())
        self.assertIn("请先在顶部选择工程", self.window.point_page.preview_label.text())

    def test_execution_and_monitor_pages_load(self) -> None:
        pid = self.create_project("P-003")
        self.context.point_service.initialize(pid, ["1F", "2F"], TemplateSet())
        self.window.execution_page.set_project(pid)
        self.assertEqual(self.window.execution_page.point_table.rowCount(), 24)
        self.assertIsNotNone(self.context.execution_service)

        self.window.monitor_page.set_project(pid)
        self.window.monitor_page.tabs.setCurrentIndex(1)
        self.window.monitor_page._refresh_chart()
        self.assertIn("没有采样数据", self.window.monitor_page.chart_summary.text())
        self.window.monitor_page._load_problems()
        self.assertEqual(self.window.monitor_page.problem_table.rowCount(), 0)

        self.window._switch_page(3)
        self.assertEqual(self.window.stack.currentIndex(), 3)
        self.window._switch_page(4)
        self.assertEqual(self.window.stack.currentIndex(), 4)

    def test_execution_map_syncs_with_point_list(self) -> None:
        """执行页地图只读：点图=选中列表行，选中列表行=高亮标记。"""
        pid = self.create_project("P-EXEC-MAP")
        self.context.point_service.initialize(pid, ["1F"], TemplateSet())
        service = self.context.map_service
        imported = service.import_floor_map(pid, "1F", make_png(320, 200))
        points = self.context.point_service.list_points(pid, "1F")
        first_id = int(points[0]["point_id"])
        second_id = int(points[1]["point_id"])
        first_marker = service.place_marker(imported.map_id, first_id, 0.2, 0.3)
        second_marker = service.place_marker(imported.map_id, second_id, 0.6, 0.7)

        page = self.window.execution_page
        page.set_project(pid)
        index = page.floor_combo.findData("1F")
        self.assertGreater(index, 0)
        page.floor_combo.setCurrentIndex(index)  # 顶部楼层 = 1F，地图应跟随
        self.app.processEvents()

        self.assertEqual(page.splitter.count(), 3)
        self.assertTrue(page.map_canvas.has_image)
        self.assertEqual(page.map_canvas.marker_count, 2)
        self.assertIn("已布点 2/12", page.map_info.text())
        self.assertEqual(page.map_floor_combo.currentData(), "1F")

        # 图上点标记 -> 选中列表行（不弹窗、不写库）
        page.map_canvas.marker_clicked.emit(second_marker)
        self.app.processEvents()
        self.assertEqual(page._current_point_id(), second_id)
        self.assertEqual(page.map_canvas.selected_marker_id, second_marker)
        self.assertIn(str(points[1]["point_name"]), page.detail_view.toPlainText())

        # 列表选中 -> 图上高亮
        self.assertTrue(page._select_point_row(first_id))
        self.app.processEvents()
        self.assertEqual(page.map_canvas.selected_marker_id, first_marker)

        # 双击列表行 -> 地图定位到该点位
        page._on_point_row_double_clicked(None)
        self.assertEqual(page.map_canvas.selected_marker_id, first_marker)

    def test_execution_map_without_floor_map_shows_hint(self) -> None:
        pid = self.create_project("P-EXEC-NOMAP")
        self.context.point_service.initialize(pid, ["1F"], TemplateSet())
        page = self.window.execution_page
        page.set_project(pid)
        self.app.processEvents()
        self.assertFalse(page.map_canvas.has_image)
        self.assertIn("还没有平面图", page.map_info.text())
        self.assertEqual(page.map_floor_combo.currentData(), None)

    def test_session_restore_across_windows(self) -> None:
        pid = self.create_project("P-RESTORE")
        self.context.point_service.initialize(pid, ["1F"], TemplateSet())
        self.window._sync_project(pid, switch_to=3)
        self.assertEqual(self.window.stack.currentIndex(), 3)
        settings_path = self.context.settings.path
        self.window.close()
        self.app.processEvents()
        self.db.close_all()

        self.db = self.db.__class__(self.db_path).init()
        context = build_context(
            self.db,
            CollectorConfig(db_path=self.db_path),
            device_service=self.context.device_service,
            settings=GuiSettings(settings_path),
        )
        second = MainWindow(context)
        self.addCleanup(second.close)
        self.addCleanup(self.app.processEvents)
        self.assertEqual(second.stack.currentIndex(), 3)
        self.assertEqual(second.execution_page._project_id, pid)
        self.assertEqual(second.results_page.project_combo.currentData(), pid)

    def test_map_tab_import_and_marker(self) -> None:
        pid = self.create_project("P-MAP")
        self.context.point_service.initialize(pid, ["1F"], TemplateSet())
        page = self.window.point_page
        page.set_project(pid)
        self.assertEqual(page.tabs.count(), 2)
        self.assertEqual(page.tabs.tabText(1), "地图布点")
        self.assertEqual(page.point_table.columnCount(), 6)
        self.assertEqual(page.marker_table.rowCount(), 12)
        self.assertFalse(page.map_replace_btn.isEnabled())

        points = self.context.point_service.list_points(pid, "1F")
        first_id = int(points[0]["point_id"])
        result = self.context.map_service.import_floor_map(pid, "1F", make_png(320, 200))
        self.context.map_service.place_marker(result.map_id, first_id, 0.5, 0.5)

        page._refresh_map_tab()
        self.assertEqual(page.map_floor_combo.currentData(), "1F")
        self.assertTrue(page.map_canvas.has_image)
        self.assertEqual(page.map_canvas.marker_count, 1)
        self.assertIn("已布点 1/12", page.map_progress_label.text())
        self.assertIn("320×200", page.map_info_label.text())
        self.assertTrue(page.map_delete_btn.isEnabled())

        page.refresh_points()
        self.assertEqual(page.point_table.item(0, 4).text(), "已布点")
        self.assertEqual(page.marker_table.item(0, 1).text(), "已布点")

        # 标点模式：点击画布落下一个未布点（直接走页面槽函数，不弹对话框）
        page._on_map_clicked(0.8, 0.6)
        self.assertEqual(page.map_canvas.marker_count, 2)
        self.assertIn("已布点 2/12", page.map_progress_label.text())

        # 拖动标记后落库
        marker_id = int(page._map_markers[first_id]["marker_id"])
        page.map_canvas.marker_moved.emit(marker_id, 0.9, 0.1)
        marker = self.context.map_service.markers(result.map_id)
        moved = [row for row in marker if int(row["marker_id"]) == marker_id][0]
        self.assertAlmostEqual(float(moved["x_norm"]), 0.9)
        self.assertAlmostEqual(float(moved["y_norm"]), 0.1)

    def test_execution_and_device_settings_saved(self) -> None:
        page = self.window.execution_page
        page.samples_spin.setValue(17)
        page.call_number_edit.setText("10010")
        page.hold_spin.setValue(12.5)
        page._save_settings()
        data = self.context.settings.execution()
        self.assertEqual(data["samples"], 17)
        self.assertEqual(data["call_number"], "10010")
        self.assertAlmostEqual(data["hold_s"], 12.5)

        self.window.device_page.interval_spin.setValue(7)
        self.window.device_page._save_device_settings()
        device = self.context.settings.device()
        self.assertEqual(device["interval_ms"], 7000)
        self.assertTrue(device["auto"])
        self.assertTrue(device["apk_auto"])

    def test_ping_target_combo_keeps_host_only(self) -> None:
        """Ping 目标：可手输，也可选国内预置目标；选中后输入框只留 IP。"""
        page = self.window.execution_page
        combo = page.ping_host_combo
        self.assertTrue(combo.isEditable())
        self.assertGreaterEqual(combo.count(), 10)
        hosts = [combo.itemData(index) for index in range(combo.count())]
        self.assertIn("223.5.5.5", hosts)
        self.assertIn("119.29.29.29", hosts)
        self.assertIn("（", combo.itemText(0))  # 下拉里带说明，方便认运营商

        # 选中「IP（说明）」后，只有 IP 进输入框 / 进 TestOptions
        combo.activated[int].emit(hosts.index("119.29.29.29"))
        self.assertEqual(combo.currentText(), "119.29.29.29")
        self.assertEqual(page._options().ping_host, "119.29.29.29")

        # 手输任意目标仍然有效，并且会写进 gui.ini
        combo.setEditText("speedtest.example.com")
        page._save_settings()
        self.assertEqual(self.context.settings.execution()["ping_host"], "speedtest.example.com")


        pid = self.create_project("P-004")
        self.context.point_service.initialize(pid, ["1F"], TemplateSet())
        point_id = int(self.context.query_service.point_list(pid)[0]["point_id"])
        PerformanceDAO(self.db).upsert_by_point(
            {
                "point_id": point_id,
                "ping_avg": 35.0,
                "ping_loss": 0.0,
                "upload_speed": 18.0,
                "download_speed": 68.0,
                "test_time": now_text(),
            }
        )
        VoiceCallDAO(self.db).upsert_call(
            {
                "point_id": point_id,
                "call_index": 1,
                "call_duration": 30.0,
                "call_quality": 5.0,
                "call_result": "connected",
                "test_time": now_text(),
            }
        )
        self.window.execution_page.set_project(pid)
        self.window.project_page.refresh()
        self.app.processEvents()
        self.assertEqual(self.window.project_page.table.rowCount(), 1)
        self.assertEqual(self.window.point_page._project_id, pid)
        self.assertEqual(self.window.monitor_page._project_id, pid)
        self.assertEqual(self.window.results_page.project_combo.currentData(), pid)
        self.window._switch_page(5)
        self.assertEqual(self.window.stack.currentIndex(), 5)
        self.assertEqual(self.window.results_page.point_table.rowCount(), 12)
        self.assertEqual(self.window.results_page.voice_table.rowCount(), 1)
        self.assertIn("P-004", self.window.results_page.summary_label.text())
        self.assertTrue(self.window.results_page.export_pdf_btn.isEnabled())
        self.assertEqual(len(self.window.NAV_ITEMS), 6)
        self.assertEqual(len(self.window._shortcuts), 11)

    def test_device_info_tabs_and_live_monitor_tiles(self) -> None:
        page = self.window.device_page
        page.refresh()
        page.runner.wait(5000)
        self.app.processEvents()
        page.runner.wait(5000)  # 扫描回调里提交的 APK 初始化 / 设备信息读取
        self.app.processEvents()
        serial = page.selected_serial
        self.assertTrue(serial)
        self.assertIn(serial, page._details)
        details = page._details[serial]
        self.assertEqual(details.value("硬件", "型号"), "V2309A")
        self.assertEqual(details.value("电池", "电池容量"), "5000 mAh")
        self.assertEqual(details.value("系统", "OS ARCHITECTURE"), "aarch64")

        self.assertEqual(page.info_tabs.count(), 4)
        self.assertEqual(page.info_tabs.tabText(1), "硬件信息")
        page.info_tabs.setCurrentIndex(1)
        self.assertEqual(page._info_rows["硬件"]["型号"].value.text(), "V2309A")
        self.assertIn("屏幕分辨率", page._info_rows["硬件"])
        self.assertIn(serial, page.info_stamp.text())

        monitor = self.window.monitor_page
        snapshot = self.context.monitor_service.sample(persist=False, with_apk=False)
        monitor._on_snapshot(snapshot)
        self.assertEqual(monitor.metric_tiles["operator"].value.text(), "中国联通")
        self.assertEqual(monitor.metric_tiles["plmn"].value.text(), "46001")
        self.assertIn("FDD", monitor.metric_tiles["band"].value.text())
        self.assertIn("MHz", monitor.metric_tiles["freq"].value.text())
        self.assertIn("（", monitor.metric_tiles["eci"].value.text())
        self.assertEqual(monitor.metric_tiles["celltype"].value.text(), "LTE FDD")
        self.assertEqual(len(monitor._history), 1)
        self.assertEqual(len(monitor.live_chart._series), 1)
        self.assertIn("最新 RSRP", monitor.live_chart_info.text())
        self.assertEqual(monitor.neighbor_table.rowCount(), 1)
        self.assertEqual(monitor.neighbor_table.item(0, 0).text(), "43")
        self.assertIn("共 1 个邻区", monitor.neighbor_info.text())
        self.assertIn("数据源 registry", monitor.neighbor_info.text())

        monitor.live_metric_combo.setCurrentIndex(2)  # SINR
        self.assertIn("SINR", monitor.live_chart_info.text())
        monitor._reset_monitor()
        self.assertEqual(len(monitor._history), 0)

    def test_monitor_gnss_card_shows_fix_and_satellites(self) -> None:
        monitor = self.window.monitor_page
        gnss = GnssFix(
            ok=True,
            provider="gps",
            latitude=30.123456,
            longitude=120.123456,
            altitude=12.3,
            accuracy_h=4.0,
            satellite_count=20,
            used_in_fix=12,
            max_cn0=42.0,
            mean_cn0=32.0,
            fix_time="2026-12-08 14:44:11",
            age_s=2.1,
            satellites=[
                GnssSatelliteInfo(
                    constellation="gps",
                    svid=3,
                    cn0=41.0,
                    elevation=45.0,
                    azimuth=123.0,
                    used_in_fix=True,
                ),
                GnssSatelliteInfo(
                    constellation="beidou",
                    svid=12,
                    cn0=38.0,
                    elevation=60.0,
                    azimuth=210.0,
                    used_in_fix=False,
                ),
            ],
        )
        monitor._on_snapshot(
            LiveSnapshot(serial="ABC123", captured_at="2026-12-08 14:46:24", gnss=gnss)
        )
        self.assertEqual(monitor.gnss_coord.text(), "30.123456, 120.123456")
        self.assertEqual(monitor.gnss_tiles["satellite"].value.text(), "12/20")
        self.assertIn("dBHz", monitor.gnss_tiles["cn0"].value.text())
        self.assertEqual(monitor.gnss_table.rowCount(), 2)
        self.assertEqual(monitor.gnss_table.item(0, 1).text(), "GPS")
        self.assertEqual(monitor.gnss_table.item(1, 1).text(), "北斗")
        self.assertEqual(monitor.gnss_table.item(0, 5).text(), "是")
        self.assertIn("北斗 1", monitor.gnss_info.text())
        self.assertIn("定位", monitor.gnss_info.text())

        monitor._on_snapshot(
            LiveSnapshot(serial="ABC123", captured_at="2026-12-08 14:46:26")
        )
        self.assertEqual(monitor.gnss_coord.text(), "—")
        self.assertEqual(monitor.gnss_table.rowCount(), 1)
        hint = monitor.gnss_table.item(0, 0)
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertIn("暂无卫星明细", hint.text())
        self.assertIn("未采集", monitor.gnss_info.text())

    def test_monitor_neighbor_table_shows_empty_hint_and_refreshes(self) -> None:
        """手机不上报邻区时给出一行说明；下一帧有邻区时占位行必须被替换。"""
        monitor = self.window.monitor_page
        empty = LiveSnapshot(
            serial="ABC123",
            captured_at="2026-12-08 14:46:24",
            rsrp=-96.0,
            earfcn=38950,
            band="B40",
            identity_source="apk",
            apk_captured_at="2026-12-08 14:46:20",
        )
        monitor._on_snapshot(empty)
        self.assertEqual(monitor.neighbor_table.rowCount(), 1)
        placeholder = monitor.neighbor_table.item(0, 0)
        self.assertIsNotNone(placeholder)
        assert placeholder is not None
        self.assertIn("暂无可用邻区", placeholder.text())
        self.assertIn("数据源 辅助 APK", monitor.neighbor_info.text())
        self.assertEqual(monitor.neighbor_table.columnSpan(0, 0), 8)

        filled = LiveSnapshot(
            serial="ABC123",
            captured_at="2026-12-08 14:46:26",
            rsrp=-96.0,
            earfcn=38950,
            band="B40",
            identity_source="apk",
            apk_captured_at="2026-12-08 14:46:25",
            neighbors=(
                LiveNeighbor(
                    pci=107,
                    earfcn=38950,
                    band="B40",
                    rsrp=-92.0,
                    rsrq=-8.0,
                    rssi=-70.0,
                    same_freq=True,
                    strong_interference=True,
                ),
            ),
        )
        monitor._on_snapshot(filled)
        self.assertEqual(monitor.neighbor_table.rowCount(), 1)
        self.assertEqual(monitor.neighbor_table.item(0, 0).text(), "107")
        self.assertEqual(monitor.neighbor_table.columnSpan(0, 0), 1)
        self.assertEqual(monitor.neighbor_table.item(0, 7).text(), "是")
        self.assertIn("共 1 个邻区", monitor.neighbor_info.text())




if __name__ == "__main__":  # pragma: no cover
    unittest.main()
