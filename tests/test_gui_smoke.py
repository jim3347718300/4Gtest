"""GUI 冒烟测试：offscreen 模式构建主窗口、模块与页面联动（无显示器也可运行）。

PyQt5 未安装时自动跳过；只验证「界面能装配 + 服务层数据能正确显示」，
不模拟鼠标点击（避免依赖弹窗）。业务规则由 services 层单测覆盖。
"""

from __future__ import annotations

import os
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:  # pragma: no cover - 环境相关
    from PyQt5.QtWidgets import QApplication, QDialog
except ImportError:  # pragma: no cover
    QApplication = None  # type: ignore[assignment]
    QDialog = None  # type: ignore[assignment]

from collector.adb_client import AdbClient
from collector.config import CollectorConfig
from collector.merge import NeighborSample, SampleMetrics
from collector.parsers.cellinfo_json import GnssFix, GnssSatelliteInfo
from collector.photo_capture import DIRECTION_ORDER
from db.dao.performance_dao import PerformanceDAO
from db.dao.photo_dao import PointPhotoDAO
from db.dao.voice_call_dao import VoiceCallDAO
from db.models import GnssSample, ServingCell, now_text
from gui.context import build_context
from gui.export_center import EXPORT_SPECS, ExportCenterDialog
from gui.main_window import MainWindow
from gui.geo_map_page import GeoMapPage
from gui.project_page import ImportPreviewDialog
from gui.settings import GuiSettings
from gui.site_cell_page import SiteCellPage
from gui.trace_page import TracePage
from services.device_service import DeviceService
from services.monitor_service import LiveNeighbor, LiveSnapshot
from services.point_template_service import TemplateSet
from services.sample_service import SampleResult, SampleResultService
from tests.collector_fixtures import (
    DEVICES_TEXT,
    FakeRunner,
    load_fixture,
)
from tests.db_base import DatabaseTestCase
from tests.indoor_fixtures import IndoorFixture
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

    def test_point_list_shows_gps_coordinate_recorded_at_test_time(self) -> None:
        """点位列表「GPS坐标」列：展示测试时入库的物理坐标，没测过显示 —。"""
        pid = self.create_project("P-GPS")
        point_id = self.add_point(pid, "1F", "大堂")
        self.window.point_page.set_project(pid)
        table = self.window.point_page.point_table
        self.assertEqual(table.columnCount(), 7)
        self.assertEqual(table.horizontalHeaderItem(5).text(), "GPS坐标")
        empty = table.item(0, 5)
        assert empty is not None
        self.assertEqual(empty.text(), "—")

        sample_time = "2026-12-09 10:00:00"
        SampleResultService(self.db).commit_sample_result(
            SampleResult(
                point_id=point_id,
                sample_time=sample_time,
                serving=[
                    ServingCell(
                        point_id=point_id,
                        sample_time=sample_time,
                        network_mode="LTE",
                        pci=42,
                        earfcn_dl=38950,
                        band="B3",
                        rsrp=-95.0,
                    )
                ],
                gnss=GnssSample(
                    point_id=point_id,
                    sample_time=sample_time,
                    provider="gps",
                    latitude=30.123456,
                    longitude=120.123456,
                    accuracy_h=4.5,
                    satellite_count=18,
                    used_in_fix=11,
                    source="apk",
                ),
            ),
            mark_done=False,
        )
        self.window.point_page.refresh_points()
        item = table.item(0, 5)
        assert item is not None
        self.assertEqual(item.text(), "30.123456, 120.123456")
    def test_execution_list_shows_gps_coordinate_after_test(self) -> None:
        """执行页点位列表同样带「GPS坐标」：测试时入库的绝对坐标直接可见，没测显示 —。"""
        pid = self.create_project("P-EXEC-GPS")
        point_id = self.add_point(pid, "1F", "电梯厅")
        page = self.window.execution_page
        page.set_project(pid)
        self.assertEqual(page.point_table.columnCount(), 8)
        self.assertEqual(page.point_table.horizontalHeaderItem(7).text(), "GPS坐标")
        empty = page.point_table.item(0, 7)
        assert empty is not None
        self.assertEqual(empty.text(), "—")

        sample_time = "2026-12-09 10:30:00"
        SampleResultService(self.db).commit_sample_result(
            SampleResult(
                point_id=point_id,
                sample_time=sample_time,
                serving=[
                    ServingCell(
                        point_id=point_id,
                        sample_time=sample_time,
                        network_mode="LTE",
                        pci=42,
                        earfcn_dl=38950,
                        band="B3",
                        rsrp=-95.0,
                    )
                ],
                gnss=GnssSample(
                    point_id=point_id,
                    sample_time=sample_time,
                    provider="gps",
                    latitude=30.123456,
                    longitude=120.123456,
                    accuracy_h=4.5,
                    satellite_count=18,
                    used_in_fix=11,
                    source="apk",
                ),
            ),
            mark_done=True,
        )
        page.refresh_points()
        item = page.point_table.item(0, 7)
        assert item is not None
        self.assertEqual(item.text(), "30.123456, 120.123456")
        self.assertIn("卫星 18 颗", item.toolTip())
        self.assertIn("水平精度 4.5 m", item.toolTip())
        self.assertIn("定位时间 2026-12-09 10:30:00", item.toolTip())

        page.point_table.selectRow(0)
        self.app.processEvents()
        detail = page.detail_view.toPlainText()
        self.assertIn("定位：30.123456, 120.123456", detail)
        self.assertIn("卫星 18 颗", detail)
        self.assertIn("定位时间 2026-12-09 10:30:00", detail)
        self.assertEqual(
            self.window.device_status.location_chip.value.text(), "30.123456, 120.123456"
        )
        self.assertIn("电梯厅", self.window.device_status.context_label.text())

    def test_execution_photo_option_and_result_photo_tab(self) -> None:
        """四周照片：执行页勾选项可保存/参与 TestOptions，结果页有只读页签。"""
        pid = self.create_project("P-PHOTO-GUI")
        point_id = self.add_point(pid, "1F", "大厅")
        page = self.window.execution_page
        page.set_project(pid)
        self.assertFalse(page.photos_check.isChecked())
        page.photos_check.setChecked(True)
        page._save_settings()
        self.assertTrue(self.context.settings.execution()["photos"])
        self.assertTrue(page._options().capture_photos)
        page.photos_check.setChecked(False)
        self.assertFalse(page._options().capture_photos)
        page._save_settings()
        self.assertFalse(self.context.settings.execution()["photos"])

        captured_at = now_text()
        PointPhotoDAO(self.db).insert_many(
            [
                {
                    "point_id": point_id,
                    "seq": seq,
                    "direction": direction,
                    "heading": 90.0,
                    "in_range": 1,
                    "file_path": f"photos/P-PHOTO-GUI/1F/p{point_id}/{seq}_{direction}.jpg",
                    "file_name": f"{seq}_{direction}.jpg",
                    "byte_size": 2048,
                    "sha256": f"{seq:064x}",
                    "captured_at": captured_at,
                    "compass_ok": 1,
                }
                for seq, direction in enumerate(DIRECTION_ORDER, start=1)
            ]
        )
        page.refresh_points()
        page.point_table.selectRow(0)
        self.app.processEvents()
        detail = page.detail_view.toPlainText()
        self.assertIn("四周照片：4 张", detail)
        self.assertIn("SHA-256", detail)
        self.assertIn("东、南、西、北", detail)

        results = self.window.results_page
        results.set_project(pid)
        results.refresh()
        self.assertEqual(results.point_table.rowCount(), 1)
        results.point_table.selectRow(0)
        self.app.processEvents()
        index = results.tabs.indexOf(results.photo_table)
        self.assertGreaterEqual(index, 0)
        self.assertEqual(results.tabs.tabText(index), "四周照片")
        self.assertEqual(results.photo_table.rowCount(), 4)
        first = results.photo_table.item(0, 0)
        digest = results.photo_table.item(0, 5)
        self.assertEqual(first.text(), "东")
        self.assertEqual(digest.text(), f"{1:064x}")
        self.assertEqual(results.photo_table.item(0, 4).text(), "2")
        self.assertIn(f"{2:064x}", results.photo_table.item(1, 5).text())

    def test_device_scan_updates_status_bar(self) -> None:
        self.window.device_page.refresh()
        self.window.device_page.runner.wait(5000)
        self.app.processEvents()
        self.window.device_page.runner.wait(5000)  # 扫描回调里提交的 APK 自动初始化任务
        self.app.processEvents()
        # 自动扫描定时器可能在回调后再启动一轮：等到本轮结束再断言状态文字
        for _ in range(20):
            if "在线" in self.window.device_page.scan_label.text():
                break
            self.window.device_page.runner.wait(200)
            self.app.processEvents()
        self.assertEqual(self.window.device_page.table.rowCount(), 1)
        self.assertIn("V2309A", self.window.device_status.device_label.text())
        self.assertEqual(self.window.device_status.operator_chip.value.text(), "中国联通")
        self.assertIn("B3", self.window.device_status.band_chip.value.text())
        self.assertIn("42", self.window.device_status.band_chip.value.text())
        self.assertIn("dBm", self.window.device_status.rsrp_chip.value.text())
        self.assertIn("在线", self.window.device_page.scan_label.text())
        self.assertEqual(self.window.device_page.table.columnCount(), 9)
        self.assertTrue(self.window.device_page.auto_apk_check.isChecked())
        apk_item = self.window.device_page.table.item(0, 8)
        self.assertIsNotNone(apk_item)
        assert apk_item is not None
        # 夹具是 1.0.0（只上报小区）：不能再显示「已就绪」误导现场
        self.assertEqual(apk_item.text(), "版本过低")
        self.assertIn("GPS", apk_item.toolTip())

    def test_floor_rule_and_navigation(self) -> None:
        pid = self.create_project("P-002")
        self.window.point_page.set_project(pid)
        self.window.point_page._apply_rule()
        expected = {floor.name for floor in self.window.point_page._plan.selected}
        self.assertEqual(self.window.point_page._checked, expected)
        self.window._switch_module(1)
        self.assertEqual(self.window.stack.currentIndex(), 1)
        self.assertTrue(self.window.nav_buttons[1].isChecked())
        self.assertEqual(self.window.current_page_key(), "device")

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
        self.assertIn("P-003", self.window.device_status.context_label.text())
        floor_index = self.window.execution_page.floor_combo.findData("1F")
        self.assertGreater(floor_index, 0)
        self.window.execution_page.floor_combo.setCurrentIndex(floor_index)
        self.app.processEvents()
        self.assertIn("1F", self.window.device_status.context_label.text())

        self.window.monitor_page.set_project(pid)
        self.window.monitor_page.tabs.setCurrentIndex(1)
        self.window.monitor_page._refresh_chart()
        self.assertIn("没有采样数据", self.window.monitor_page.chart_summary.text())
        self.window.monitor_page._load_problems()
        self.assertEqual(self.window.monitor_page.problem_table.rowCount(), 0)

        self.window._switch_page("execution")
        self.assertEqual(self.window.stack.currentIndex(), 1)
        self.assertEqual(self.window.current_page_key(), "execution")
        self.window._switch_page("monitor")
        self.assertEqual(self.window.stack.currentIndex(), 1)
        self.assertEqual(self.window.current_page_key(), "monitor")

    def test_module_navigation_and_shortcuts(self) -> None:
        """5 个一级模块，页内 Tab 承载轨迹/工参/地理图/室内热力图，并参与工程同步。"""
        pid = self.create_project("P-NAV5")
        self.window._sync_project(pid)
        self.assertEqual(len(self.window.NAV_ITEMS), 5)
        self.assertEqual(
            [item[0] for item in self.window.NAV_ITEMS],
            ["工程与点位", "设备与采集", "轨迹与地图", "结果与导出", "工参与资料"],
        )
        for page_key, module_index, page in (
            ("trace", 2, self.window.trace_page),
            ("geo", 2, self.window.geo_map_page),
            ("scan", 2, self.window.scan_page),
            ("indoor", 2, self.window.indoor_page),
            ("results", 3, self.window.results_page),
            ("site", 4, self.window.site_cell_page),
        ):
            self.window._switch_page(page_key)
            self.assertEqual(self.window.stack.currentIndex(), module_index)
            self.assertTrue(self.window.nav_buttons[module_index].isChecked())
            current = self.window._page_tabs[page_key].currentWidget()
            self.assertIs(current.widget(), page)
            self.assertIs(self.window._page_scrolls[page_key], current)
            self.assertEqual(self.window.current_page_key(), page_key)
            self.assertEqual(page._project_id, pid)
        self.assertTrue(self.window._shortcuts[4].key().toString().endswith("5"))
        self.window._switch_module(0)
        self.assertIn("Ctrl+1~5", self.window.sidebar_hint.text())
        self.assertEqual(self.window._page_tabs["points"].count(), 2)
        self.assertEqual(self.window._page_tabs["geo"].count(), 4)
        self.assertEqual(self.window._page_tabs["indoor"].count(), 4)
        self.assertEqual(self.window._page_tabs["monitor"].count(), 3)

    def test_window_geometry_fits_1280x672_screen(self) -> None:
        """按 14 寸 1080P / 150% 的 1280x672 可用区域计算启动尺寸。"""
        from PyQt5.QtCore import QRect

        with patch.object(
            MainWindow, "_available_screen_geometry", return_value=QRect(0, 0, 1280, 672)
        ):
            self.window._apply_initial_geometry()
        self.assertEqual((self.window.width(), self.window.height()), (1248, 640))
        self.assertLessEqual(self.window.minimumWidth(), 1280)
        self.assertLessEqual(self.window.minimumHeight(), 672)

    def test_pages_are_scrollable_on_14_inch_1080p(self) -> None:
        """14 寸 1080P / 150% 缩放约为 1280x672；窗口不得超出且页面可滚动。"""
        from PyQt5.QtCore import Qt

        self.window.resize(1240, 640)
        self.window._switch_page("execution")
        self.app.processEvents()
        self.assertLessEqual(self.window.minimumWidth(), 1280)
        self.assertLessEqual(self.window.minimumHeight(), 680)
        self.assertLessEqual(self.window.width(), 1280)
        self.assertLessEqual(self.window.height(), 680)
        scroll = self.window._page_scrolls["execution"]
        self.assertIs(scroll.widget(), self.window.execution_page)
        self.assertTrue(scroll.widgetResizable())
        # 执行页配置区较高；640 逻辑高度下应出现可用的垂直滚动范围。
        self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
        # 窄屏下三列横排改为竖排，避免 466px 的整页横向滚动。
        self.assertEqual(self.window.execution_page.splitter.orientation(), Qt.Vertical)
        self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)

    def test_geo_map_page_registers_source_and_projects_traces(self) -> None:
        """地理图页：登记离线底图 + 会话轨迹归一化上图（坐标转换走服务层）。"""
        pid = self.create_project("P-GEO-GUI")
        point_id = self.add_point(pid, "1F", "大厅")
        trace_service = self.context.trace_service
        session_id = trace_service.start_session(pid, "地理会话")
        for index in range(2):
            trace_service.record_sample(
                session_id,
                pid,
                point_id,
                SampleMetrics(
                    index=index,
                    captured_at=datetime(2026, 12, 9, 11, 0, index),
                    valid=True,
                    in_service=True,
                    rsrp=-90.0 - index,
                    pci=42,
                    earfcn=1300,
                    band="B3",
                    gnss=GnssFix(
                        ok=True,
                        latitude=30.1000 + index * 0.001,
                        longitude=120.2000 + index * 0.001,
                    ),
                ),
            )
        image_path = Path(self._tmp_dir.name) / "geo.png"
        image_path.write_bytes(make_png(320, 200))

        page = GeoMapPage(self.context)
        self.addCleanup(page.deleteLater)
        page.set_project(pid)
        self.app.processEvents()
        page._new_source()
        page.name_edit.setText("园区底图")
        page.kind_combo.setCurrentIndex(page.kind_combo.findData("wgs84"))
        page.file_edit.setText(str(image_path))
        page.bounds_edit.setText("30.0995,120.1995,30.1015,120.2015")
        page._save_source()
        self.app.processEvents()

        self.assertEqual(page.source_table.rowCount(), 1)
        self.assertIsNotNone(page._geo_id)
        self.assertTrue(page.map_canvas.has_image)
        self.assertEqual(page.map_canvas.point_count, 2)
        self.assertIn("轨迹点 2 条", page.map_info.text())
        self.assertEqual(page.session_combo.findData(session_id) >= 0, True)

        page.session_combo.setCurrentIndex(page.session_combo.findData(session_id))
        self.app.processEvents()
        self.assertIn(f"会话 #{session_id}", page.map_info.text())
        self.assertEqual(page.map_canvas.point_count, 2)

    def test_site_cell_page_saves_cell_and_neighbors(self) -> None:
        """工参页：表单保存小区 + 邻区表整组保存（校验/落库都走服务层）。"""
        pid = self.create_project("P-SITE-GUI")
        page = SiteCellPage(self.context)
        self.addCleanup(page.deleteLater)
        page.set_project(pid)
        self.app.processEvents()
        self.assertEqual(page.cell_table.rowCount(), 0)

        values = {
            "site_name": "A 站",
            "cell_name": "A-1",
            "pci": "42",
            "ci": "139814401",
            "earfcn": "1300",
            "band": "B3",
            "bandwidth": "15",
            "latitude": "30.123456",
            "longitude": "120.123456",
        }
        for key, value in values.items():
            page.fields[key].setText(value)
        page._save_cell()
        self.app.processEvents()
        self.assertEqual(page.cell_table.rowCount(), 1)
        self.assertIsNotNone(page._cell_id)
        self.assertEqual(page.cell_table.item(0, 0).text(), "A 站")
        self.assertEqual(page.cell_table.item(0, 2).text(), "42")
        self.assertIn("正在编辑", page.editor_info.text())

        page._add_neighbor_row()
        page.neighbor_table.item(0, 0).setText("43")
        page.neighbor_table.item(0, 2).setText("1300")
        page.neighbor_table.item(0, 3).setText("B3")
        page._save_neighbors()
        self.app.processEvents()
        self.assertEqual(page.neighbor_table.rowCount(), 1)
        self.assertEqual(page.service.list_neighbors(page._cell_id)[0]["neighbor_pci"], 43)
        self.assertIn("邻区 1 条", page.neighbor_info.text())

        page._new_cell()
        page.fields["site_name"].setText("B 站")
        page.fields["cell_name"].setText("B-1")
        page.fields["pci"].setText("43")
        page.fields["ci"].setText("139814402")
        page._save_cell()
        self.app.processEvents()
        self.assertEqual(page.cell_table.rowCount(), 2)
        self.assertEqual(page.cell_table.item(0, 7).text(), "1")

    def test_trace_page_lists_session_and_replays(self) -> None:
        """轨迹页：会话摘要 + 轨迹表 + 滑块回放（直接构建页面，不依赖主窗口导航）。"""
        pid = self.create_project("P-TRACE-GUI")
        point_id = self.add_point(pid, "1F", "大厅")
        service = self.context.trace_service
        self.assertIsNotNone(service)
        session_id = service.start_session(pid, "GUI 轨迹会话")
        for index in range(3):
            service.record_sample(
                session_id,
                pid,
                point_id,
                SampleMetrics(
                    index=index,
                    captured_at=datetime(2026, 12, 9, 10, 0, index),
                    valid=True,
                    in_service=True,
                    rsrp=-90.0 - index,
                    rsrq=-10.0,
                    sinr=12.0,
                    pci=42,
                    ci=139814401,
                    earfcn=1300,
                    band="B3",
                    gnss=GnssFix(
                        ok=True,
                        latitude=30.1 + index * 1e-5,
                        longitude=120.2 + index * 1e-5,
                    ),
                    neighbors=[NeighborSample(pci=43, earfcn=1300, rsrp=-105.0)],
                ),
            )

        page = TracePage(self.context)
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.stop)
        page.set_project(pid)
        self.app.processEvents()

        index = page.session_combo.findData(session_id)
        self.assertGreaterEqual(index, 0)
        page.session_combo.setCurrentIndex(index)
        self.app.processEvents()
        self.assertEqual(page.trace_table.rowCount(), 3)
        self.assertEqual(page.playback_canvas.point_count, 3)
        self.assertEqual(page.session_combo.currentData(), session_id)
        self.assertIn("3 条", page.session_combo.currentText())
        self.assertIn("轨迹 3 条", page.session_info.text())
        self.assertTrue(page.pause_btn.isEnabled())
        self.assertTrue(page.collect_btn.isEnabled())

        page.trace_table.selectRow(2)
        self.app.processEvents()
        self.assertEqual(page.playback_slider.value(), 2)
        self.assertEqual(page.playback_canvas.current_index, 2)
        self.assertIn("第 3/3 条", page.replay_position.text())
        self.assertIn("RSRP -92 dBm", page.replay_detail.text())
        self.assertIn("30.10002", page.replay_detail.text())

        page._step_playback(-1)
        self.assertEqual(page.playback_slider.value(), 1)
        self.assertEqual(page.playback_canvas.current_index, 1)
        page._toggle_playback()
        self.assertTrue(page.play_btn.text() in ("播放", "暂停"))
        page._stop_playback()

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
        self.window._sync_project(pid, switch_to="execution")
        self.assertEqual(self.window.stack.currentIndex(), 1)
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
        self.assertEqual(second.stack.currentIndex(), 1)
        self.assertEqual(second.current_page_key(), "execution")
        self.assertEqual(second.execution_page._project_id, pid)
        self.assertEqual(second.results_page.project_combo.currentData(), pid)

    def test_map_tab_import_and_marker(self) -> None:
        pid = self.create_project("P-MAP")
        self.context.point_service.initialize(pid, ["1F"], TemplateSet())
        page = self.window.point_page
        page.set_project(pid)
        self.assertEqual(page.tabs.count(), 2)
        self.assertEqual(page.tabs.tabText(1), "地图布点")
        self.assertEqual(page.point_table.columnCount(), 7)
        self.assertEqual(page.point_table.horizontalHeaderItem(5).text(), "GPS坐标")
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
        self.assertEqual(page.marker_table.columnCount(), 3)
        self.assertEqual(page.marker_table.horizontalHeaderItem(2).text(), "GPS基点")

        # GPS 基点勾选立即落库，并让旧配准状态失效/重算。
        from PyQt5.QtCore import Qt

        anchor_item = page.marker_table.item(0, 2)
        assert anchor_item is not None
        anchor_item.setCheckState(Qt.Checked)
        self.app.processEvents()
        marker_row = self.context.map_service.marker_points(pid)[first_id]
        self.assertEqual(int(marker_row["gps_anchor"]), 1)
        self.assertEqual(
            self.context.indoor_calibration_service.status(result.map_id).anchor_total, 1
        )
        anchor_item.setCheckState(Qt.Unchecked)
        self.app.processEvents()
        marker_row = self.context.map_service.marker_points(pid)[first_id]
        self.assertEqual(int(marker_row["gps_anchor"]), 0)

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

    def test_indoor_heatmap_page_loads_calibrated_floor(self) -> None:
        """室内热力图页：配准后显示底图 + 叠加层 + 图层/指标选择。"""
        fixture = IndoorFixture(self.db, self.project_service, point_count=4)
        corners = [(10.0, 10.0), (389.0, 10.0), (10.0, 289.0), (389.0, 289.0)]
        for index, pixel in enumerate(corners):
            fixture.add_anchor(index, pixel, rsrp=-80.0 - index)
        fixture.calibration.calibrate(fixture.map_id)
        fixture.add_scan(
            (200.0, 150.0),
            rsrp=-70.0,
            pci=43,
            ci=200,
            enb_id=2000,
            earfcn=100,
            band="B1",
        )

        page = self.window.indoor_page
        page.set_project(fixture.project_id)
        self.app.processEvents()
        self.assertEqual(page.floor_combo.currentData(), "1F")
        self.assertTrue(page.map_canvas.has_image)
        self.assertTrue(page.map_canvas.has_overlay)
        self.assertGreaterEqual(page.layer_combo.count(), 2)
        self.assertIn("配准", page.calibration_label.text())
        self.assertIsNotNone(page._data)
        self.assertIn("点位", page.heatmap_info.text())
        self.assertTrue(page.include_scan_check.isChecked())
        self.assertEqual(page._data.scan_sample_count, 1)
        self.assertGreaterEqual(page.layer_combo.findData("band|B1|100"), 0)

        band_index = page.layer_combo.findData("band|B3|1300")
        self.assertGreaterEqual(band_index, 0)
        page.layer_combo.setCurrentIndex(band_index)
        self.app.processEvents()
        self.assertIn("B3", page.heatmap_info.text())
        self.assertTrue(page.export_btn.isEnabled())

        page.include_scan_check.setChecked(False)
        self.app.processEvents()
        self.assertEqual(page._data.scan_sample_count, 0)
        page.include_scan_check.setChecked(True)

    def test_scan_page_loads_calibrated_floor_and_respects_execution(self) -> None:
        fixture = IndoorFixture(self.db, self.project_service, point_count=4)
        corners = [(10.0, 10.0), (389.0, 10.0), (10.0, 289.0), (389.0, 289.0)]
        for index, pixel in enumerate(corners):
            fixture.add_anchor(index, pixel, rsrp=-80.0 - index)
        fixture.calibration.calibrate(fixture.map_id)
        fixture.add_scan((200.0, 150.0), rsrp=-70.0)
        fixture.add_scan((220.0, 170.0), rsrp=-72.0)

        page = self.window.scan_page
        page.set_project(fixture.project_id)
        self.app.processEvents()
        self.assertEqual(page.floor_combo.currentData(), "1F")
        self.assertTrue(page.map_canvas.has_image)
        self.assertTrue(page.map_canvas.has_path)
        self.assertIsNotNone(page._target)
        self.assertTrue(page.start_btn.isEnabled())
        self.assertIn("2 条", page.stats_label.text())

        page.set_execution_running(True)
        self.assertFalse(page.start_btn.isEnabled())
        page.set_execution_running(False)
        self.assertTrue(page.start_btn.isEnabled())

        monitor = self.window.monitor_page
        monitor._running = True
        monitor.timer.start()
        with patch.object(monitor, "_tick", return_value=None):
            self.window._on_scan_state(True)
            self.assertTrue(monitor._paused_for_scan)
            self.assertFalse(monitor.timer.isActive())
            self.window._on_scan_state(False)
            self.assertTrue(monitor.timer.isActive())
        monitor._stop_live()

    def test_execution_stops_running_scan(self) -> None:
        fixture = IndoorFixture(self.db, self.project_service, point_count=4)
        corners = [(10.0, 10.0), (389.0, 10.0), (10.0, 289.0), (389.0, 289.0)]
        for index, pixel in enumerate(corners):
            fixture.add_anchor(index, pixel)
        fixture.calibration.calibrate(fixture.map_id)
        page = self.window.scan_page
        page.set_project(fixture.project_id)
        self.app.processEvents()
        self.assertTrue(page.start_btn.isEnabled())

        monitor = self.window.monitor_page
        monitor._running = True
        monitor.timer.start()
        page._running = True
        page.timer.start()
        with patch.object(monitor, "_tick", return_value=None):
            self.window._on_run_state(True, "开始执行")
        self.assertFalse(page._running)
        self.assertFalse(page.timer.isActive())
        self.assertFalse(page.start_btn.isEnabled())
        with patch.object(monitor, "_tick", return_value=None):
            self.window._on_run_state(False, "执行结束")
        self.assertTrue(page.start_btn.isEnabled())
        monitor._stop_live()

    def test_execution_pauses_and_resumes_monitor_only_if_still_running(self) -> None:
        monitor = self.window.monitor_page
        monitor._running = True
        monitor.timer.start()
        self.window._on_run_state(True, "开始执行")
        self.assertTrue(monitor._paused_for_execution)
        self.assertTrue(monitor._running)
        self.assertFalse(monitor.timer.isActive())

        # 用户在执行期间主动停止：执行结束后不得自动恢复。
        monitor._stop_live()
        self.window._on_run_state(False, "执行结束")
        self.assertFalse(monitor._running)
        self.assertFalse(monitor.timer.isActive())
        self.assertFalse(monitor._paused_for_execution)

        # 正常情况：执行结束自动恢复。
        monitor._running = True
        monitor.timer.start()
        self.window._on_run_state(True, "开始执行")
        with patch.object(monitor, "_tick", return_value=None):
            self.window._on_run_state(False, "执行结束")
        self.assertTrue(monitor._running)
        self.assertFalse(monitor._paused_for_execution)
        monitor._stop_live()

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
        self.window._switch_page("results")
        self.assertEqual(self.window.stack.currentIndex(), 3)
        self.assertEqual(self.window.results_page.point_table.rowCount(), 12)
        self.assertEqual(self.window.results_page.voice_table.rowCount(), 1)
        self.assertIn("P-004", self.window.results_page.summary_label.text())
        self.assertTrue(self.window.results_page.export_center_btn.isEnabled())
        self.assertEqual(len(self.window.NAV_ITEMS), 5)
        self.assertEqual(len(self.window._shortcuts), 10)

    def test_project_archive_buttons_export_and_import(self) -> None:
        """工程页：导出工程包 + 预览对话框 + 后台导入（不真正弹系统对话框）。"""
        pid = self.create_project("P-ARCHIVE-GUI")
        self.add_point(pid, "1F", "大厅")
        page = self.window.project_page
        page.refresh()
        self.app.processEvents()
        self.assertTrue(page.export_btn.isEnabled())
        self.assertTrue(page.import_btn.isEnabled())

        archive_path = Path(self._tmp_dir.name) / "gui.4gproj"
        with patch("gui.project_page.choose_export_path", return_value=archive_path), patch(
            "gui.project_page.show_info"
        ), patch("gui.project_page.show_error"):
            page._export_project()
            page.runner.wait(5000)
            self.app.processEvents()
        self.assertTrue(archive_path.is_file())
        self.assertTrue(page.export_btn.isEnabled())

        info = self.context.archive_service.inspect_package(archive_path)
        dialog = ImportPreviewDialog(info, page)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.project_no(), "P-ARCHIVE-GUI-导入1")
        dialog.no_edit.setText("GUI-IMPORT")
        self.assertEqual(dialog.project_no(), "GUI-IMPORT")

        with patch(
            "gui.project_page.QFileDialog.getOpenFileName",
            return_value=(str(archive_path), "4G 工程包 (*.4gproj)"),
        ), patch.object(
            ImportPreviewDialog, "exec_", return_value=QDialog.Accepted
        ), patch.object(
            ImportPreviewDialog, "project_no", return_value="GUI-IMPORT"
        ), patch(
            "gui.project_page.show_info"
        ), patch("gui.project_page.show_error"):
            page._import_project()
            page.runner.wait(5000)
            self.app.processEvents()
        rows = self.context.project_service.list_projects()
        self.assertEqual(len(rows), 2)
        imported = next(row for row in rows if row["project_no"] == "GUI-IMPORT")
        self.assertEqual(imported["site_name"], "测试站点")
        self.assertTrue(page.import_btn.isEnabled())

    def test_export_center_batches_csv_to_timestamped_folder(self) -> None:
        """导出中心：勾选多项 -> 同一批次目录 -> 文件名稳定、内容可读。"""
        pid = self.create_project("P-EXPORT")
        self.context.point_service.initialize(pid, ["1F"], TemplateSet())
        self.assertEqual(len(EXPORT_SPECS), 9)
        export_root = Path(self._tmp_dir.name) / "exports"
        dialog = ExportCenterDialog(
            self.context,
            pid,
            preselected=("summary", "serving"),
        )
        self.addCleanup(dialog.deleteLater)
        dialog.directory_edit.setText(str(export_root))
        dialog.open_check.setChecked(False)
        self.assertEqual(len(dialog._selected_specs()), 2)
        with patch("gui.export_center.show_info"), patch("gui.export_center.show_error"):
            dialog._run()
        self.assertIsNotNone(dialog.exported_dir)
        assert dialog.exported_dir is not None
        self.assertTrue((dialog.exported_dir / "点位汇总.csv").is_file())
        self.assertTrue((dialog.exported_dir / "服务小区明细.csv").is_file())
        self.assertGreaterEqual(dialog.exported_rows, 12)
        text = (dialog.exported_dir / "点位汇总.csv").read_text(encoding="utf-8-sig")
        self.assertIn("工程编号", text)
        self.assertIn("P-EXPORT", text)
        self.assertEqual(str(export_root), self.context.settings.export_dir())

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
        self.assertEqual(
            self.window.device_status.location_chip.value.text(), "30.123456, 120.123456"
        )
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
        self.assertEqual(self.window.device_status.location_chip.value.text(), "—")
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
