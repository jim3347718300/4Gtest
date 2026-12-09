"""导出单测：CSV 列/编码与 PDF 报告生成。"""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:  # pragma: no cover - 环境相关
    from PyQt5.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    QApplication = None  # type: ignore[assignment]

from db.dao.neighbor_cell_dao import NeighborCellDAO
from db.dao.performance_dao import PerformanceDAO
from db.dao.rf_event_dao import RfEventDAO
from db.dao.serving_cell_dao import ServingCellDAO
from db.dao.voice_call_dao import VoiceCallDAO
from gui.exporters import (
    VOICE_COLUMNS,
    build_report_html,
    export_event_csv,
    export_neighbor_csv,
    export_performance_csv,
    export_serving_csv,
    export_summary_csv,
    export_voice_csv,
    rows_for_csv,
    safe_filename_component,
    timestamp_name,
    write_pdf_report,
)
from services.query_service import QueryService
from tests.db_base import DatabaseTestCase


@unittest.skipUnless(QApplication is not None, "PyQt5 未安装，跳过导出测试")
class ExportersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])  # type: ignore[misc]

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self.out = Path(self._tmp_dir.name)
        self.project = {
            "project_no": "P-001",
            "site_name": "测试 <站点>",
            "operator": "cucc",
            "status": "testing",
            "test_spec": "室内分布工程勘测表2",
        }
        self.aggregate = {
            "points": {"total": 2, "done": 1, "failed": 1, "pending": 0},
            "serving": {"rsrp_avg": -88.5, "rsrp_min": -101.0, "rsrq_avg": -9.0, "sinr_avg": 12.3},
            "performance": {
                "ping_avg": 35.2,
                "ping_loss_avg": 0.0,
                "download_avg": 68.4,
                "upload_avg": 18.2,
            },
            "events": {"weak_coverage": 1},
        }
        self.points = [
            {
                "floor": "1F",
                "point_name": "会议室",
                "test_status": "done",
                "serving_sample_cnt": 20,
                "rsrp_avg": -88.5,
                "sinr_avg": 12.3,
                "ping_avg": 35.2,
                "download_speed": 68.4,
                "avg_call_quality": 4.5,
                "call_cnt": 5,
                "call_ok_cnt": 5,
            },
            {
                "floor": "2F",
                "point_name": "走廊",
                "test_status": "failed",
                "serving_sample_cnt": 0,
                "rsrp_avg": None,
                "sinr_avg": None,
                "ping_avg": None,
                "download_speed": None,
                "avg_call_quality": None,
                "call_cnt": 0,
                "call_ok_cnt": 0,
            },
        ]

    def test_summary_csv_is_excel_friendly(self) -> None:
        path = self.out / "summary.csv"
        export_summary_csv(path, self.points[:1])
        raw = path.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "CSV 应带 UTF-8 BOM")
        text = path.read_text(encoding="utf-8-sig")
        self.assertIn("楼层", text)
        self.assertIn("会议室", text)
        self.assertIn("-88.5", text)

    def test_csv_formula_injection_guard_covers_text_and_enums(self) -> None:
        path = self.out / "injection.csv"
        export_summary_csv(
            path,
            [
                {
                    "point_name": "=cmd|' /C calc'!A0",
                    "location_desc": "@SUM(1+1)",
                    "remark": "-1+1",
                    "point_type": "=bad_enum",
                }
            ],
        )
        text = path.read_text(encoding="utf-8-sig")
        self.assertIn("'=cmd|' /C calc'!A0", text)
        self.assertIn("'@SUM(1+1)", text)
        self.assertIn("'-1+1", text)
        self.assertIn("'=bad_enum", text)

    def test_report_html_escapes_and_contains_summary(self) -> None:
        html_text = build_report_html(
            self.project,
            self.aggregate,
            self.points,
            [
                {
                    "floor": "1F",
                    "point_name": "会议室",
                    "call_index": 1,
                    "call_duration": 30.0,
                    "call_quality": 5.0,
                    "call_result": "connected",
                }
            ],
            generated_at="2026-12-08 10:00:00",
        )
        self.assertIn("4G 室内分布工程测试报告", html_text)
        self.assertIn("&lt;站点&gt;", html_text)
        self.assertIn("2026-12-08 10:00:00", html_text)
        self.assertIn("会议室", html_text)

    def test_pdf_report_written(self) -> None:
        html_text = build_report_html(
            self.project, self.aggregate, self.points, [], generated_at="2026-12-08 10:00:00"
        )
        path = self.out / "report.pdf"
        write_pdf_report(path, html_text)
        self.assertTrue(path.exists())
        self.assertGreater(path.stat().st_size, 1000)
        self.assertTrue(path.read_bytes().startswith(b"%PDF"))

    def test_pdf_voice_table_limit_is_documented(self) -> None:
        voice = {
            "floor": "1F",
            "point_name": "会议室",
            "call_index": 1,
            "call_duration": 30.0,
            "call_quality": 5.0,
            "call_result": "connected",
        }
        html_text = build_report_html(
            self.project, self.aggregate, self.points, [voice] * 801
        )
        self.assertIn("拨测表仅显示前 800 行，共 801 条记录", html_text)

    def test_filename_component_is_windows_safe(self) -> None:
        self.assertEqual(safe_filename_component('P:<>"/\\|?*'), "P_________")
        self.assertEqual(safe_filename_component("CON"), "_CON")
        self.assertEqual(safe_filename_component("   "), "未命名")
        name = timestamp_name("P:001_测试结果", "csv")
        self.assertNotIn(":", name)
        self.assertTrue(name.endswith(".csv"))


@unittest.skipUnless(QApplication is not None, "PyQt5 未安装，跳过详细报告测试")
class DetailedReportTest(unittest.TestCase):
    """详细 PDF 报告：章节顺序、空值口径、图表资源与热力图附页。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])  # type: ignore[misc]

    def setUp(self) -> None:
        from PyQt5.QtGui import QColor, QImage

        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self.out = Path(self._tmp_dir.name)
        self.heatmap = QImage(320, 220, QImage.Format_ARGB32)
        self.heatmap.fill(QColor("#dbeafe"))
        self.legend = QImage(220, 50, QImage.Format_ARGB32)
        self.legend.fill(QColor("#ffffff"))

    def _report(self, *, heatmap: bool = True):
        from gui.report_document import HeatmapReportPage, build_detailed_report

        heatmaps = (
            [
                HeatmapReportPage(
                    title="1F · 总体 · RSRP 热力图",
                    image=self.heatmap,
                    subtitle="1F 平面图",
                    legend=self.legend,
                    metadata=("样本：2", "指标：RSRP"),
                    note="仅用于现场优化参考。",
                )
            ]
            if heatmap
            else []
        )
        return build_detailed_report(
            project={
                "project_no": "P:001",
                "site_name": "测试 <站点>",
                "operator": "cucc",
                "status": "testing",
                "test_spec": "室内分布工程勘测表2",
            },
            points=[
                {
                    "point_id": 1,
                    "floor": "1F",
                    "point_name": "会议室",
                    "point_type": "indoor",
                    "test_status": "done",
                    "location_desc": "东侧靠窗",
                    "remark": "重点覆盖",
                    "photo_count": 4,
                },
                {
                    "point_id": 2,
                    "floor": "2F",
                    "point_name": "走廊",
                    "point_type": "corridor",
                    "test_status": "failed",
                    "location_desc": "",
                    "remark": "",
                    "photo_count": 0,
                },
            ],
            aggregate={
                "points": {"total": 2, "done": 1, "failed": 1, "pending": 0},
                "serving": {"rsrp_avg": -95.0, "sinr_avg": 9.0},
                "performance": {
                    "ping_avg": 35.2,
                    "ping_loss_avg": 0.0,
                    "download_avg": 68.4,
                    "upload_avg": 18.2,
                },
                "events": {"weak_coverage": 1},
            },
            serving_by_point={
                1: [
                    {
                        "point_id": 1,
                        "sample_time": "2026-12-08 10:00:00",
                        "pci": 100,
                        "ci": 10101,
                        "enb_id": 101,
                        "earfcn_dl": 1300,
                        "band": "B3",
                        "rsrp": -80.0,
                        "rsrq": -10.0,
                        "sinr": 15.0,
                        "mac_throughput": 55.0,
                    },
                    {
                        "point_id": 1,
                        "sample_time": "2026-12-08 10:00:02",
                        "pci": 100,
                        "ci": 10101,
                        "enb_id": 101,
                        "earfcn_dl": 1300,
                        "band": "B3",
                        "rsrp": -84.0,
                        "rsrq": -11.0,
                        "sinr": 13.0,
                        "mac_throughput": 48.0,
                    },
                ]
            },
            performance_by_point={
                1: {
                    "point_id": 1,
                    "ping_avg": 30.0,
                    "ping_loss": 0.0,
                    "download_speed": 68.4,
                    "upload_speed": 18.2,
                    "test_time": "2026-12-08 10:00:00",
                }
            },
            voice_by_point={
                1: [
                    {
                        "point_id": 1,
                        "call_index": 1,
                        "test_time": "2026-12-08 10:01:00",
                        "call_duration": 30.0,
                        "call_quality": 4.5,
                        "call_result": "connected",
                    }
                ]
            },
            event_by_point={
                1: [
                    {
                        "point_id": 1,
                        "event_time": "2026-12-08 10:03:00",
                        "event_type": "weak_coverage",
                        "event_detail": "RSRP 低于 -110",
                        "rsrp_before": -110.0,
                    }
                ]
            },
            gnss_by_point={
                1: [
                    {
                        "point_id": 1,
                        "gnss_id": 1,
                        "provider": "gps",
                        "latitude": 31.2,
                        "longitude": 121.4,
                        "satellite_count": 12,
                        "used_in_fix": 8,
                        "max_cn0": 45.0,
                        "mean_cn0": 38.0,
                        "fix_time": "2026-12-08 10:00:00",
                    }
                ]
            },
            satellite_by_point={
                1: [
                    {
                        "point_id": 1,
                        "constellation": "gps",
                        "svid": 8,
                        "cn0": 42.0,
                        "elevation": 55.0,
                        "azimuth": 120.0,
                        "used_in_fix": 1,
                        "sample_time": "2026-12-08 10:00:00",
                    }
                ]
            },
            heatmaps=heatmaps,
            generated_at="2026-12-08 10:00:00",
        )

    def test_sections_are_ordered_and_escape_user_text(self) -> None:
        html = self._report().html
        for heading in (
            "4G 室内分布工程测试报告",
            "一、总体概况",
            "二、点位总览",
            "三、逐点位详情",
            "四、总体统计图表",
            "五、室内热力图",
        ):
            self.assertIn(heading, html)
        self.assertLess(html.index("一、总体概况"), html.index("二、点位总览"))
        self.assertLess(html.index("二、点位总览"), html.index("三、逐点位详情"))
        self.assertLess(html.index("三、逐点位详情"), html.index("四、总体统计图表"))
        self.assertLess(html.index("四、总体统计图表"), html.index("五、室内热力图"))
        self.assertIn("&lt;站点&gt;", html)
        self.assertIn("室内分布工程勘测表2", html)

    def test_tables_cover_problem_points_and_empty_values(self) -> None:
        html = self._report().html
        self.assertIn("1.6 分楼层汇总", html)
        self.assertIn("1.7 服务小区分布", html)
        self.assertIn("1.9 问题点位清单", html)
        self.assertIn("会议室", html)
        self.assertIn("走廊", html)
        self.assertIn("诊断结论", html)
        self.assertIn("—", html)
        self.assertNotIn("None", html)

    def test_chart_and_heatmap_resources_are_registered(self) -> None:
        report = self._report()
        for key in (
            "point_1_rsrp",
            "point_1_sinr",
            "chart_rsrp_hist",
            "chart_sinr_hist",
            "chart_coverage_donut",
            "chart_point_rsrp",
            "chart_point_download",
            "heatmap_1",
            "heatmap_1_legend",
        ):
            self.assertIn(key, report.resources)
        sources = set(re.findall(r"src='([^']+)'", report.html))
        self.assertTrue(sources)
        for source in sources:
            self.assertIn(source, report.resources, f"HTML 引用了未注册的图片：{source}")
        # 左右并排的图表会合成一张图，资源键以原键名开头，便于追溯与测试。
        for key in ("point_1_rsrp", "chart_rsrp_hist", "chart_point_download"):
            self.assertTrue(
                any(source == key or source.startswith(f"{key}__") for source in sources),
                f"报告未嵌入图表：{key}",
            )
        self.assertIn("heatmap_1", sources)
        self.assertGreater(
            report.html.index("heatmap_1"), report.html.index("四、总体统计图表")
        )

    def test_pdf_repeats_table_headers_across_pages(self) -> None:
        from PyQt5.QtGui import QTextDocument, QTextTable
        from gui.exporters import _repeat_table_headers

        document = QTextDocument()
        document.setHtml(
            "<table><thead><tr><th>点位</th><th>RSRP</th><th>状态</th></tr></thead>"
            "<tbody><tr><td>A</td><td>-80</td><td>完成</td></tr></tbody></table>"
        )
        _repeat_table_headers(document.rootFrame())
        tables = [
            child
            for child in document.rootFrame().childFrames()
            if isinstance(child, QTextTable)
        ]
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0].format().headerRowCount(), 1)

    def test_pdf_embeds_resources(self) -> None:
        report = self._report()
        with_resource = self.out / "detailed.pdf"
        write_pdf_report(with_resource, report.html, report.resources)
        self.assertGreater(with_resource.stat().st_size, 3000)
        self.assertTrue(with_resource.read_bytes().startswith(b"%PDF"))

        without_heatmap = self._report(heatmap=False)
        self.assertNotIn("五、室内热力图", without_heatmap.html)
        plain = self.out / "plain.pdf"
        write_pdf_report(plain, without_heatmap.html, without_heatmap.resources)
        self.assertGreater(plain.stat().st_size, 1000)


@unittest.skipUnless(QApplication is not None, "PyQt5 未安装，跳过导出测试")
class QueryServiceExportTest(DatabaseTestCase):
    """用真实数据库验证查询服务输出能直接进入导出层（dict 转换、楼层过滤）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])  # type: ignore[misc]

    def setUp(self) -> None:
        super().setUp()
        self.out = Path(self._tmp_dir.name)
        self.pid = self.create_project("P:001", site_name="测试站点")
        self.p1 = self.add_point(
            self.pid,
            "1F",
            "会议室",
            point_type="indoor",
            location_desc="东侧靠窗",
            remark="重点覆盖",
        )
        self.p2 = self.add_point(
            self.pid, "2F", "走廊", point_type="corridor", remark="复测"
        )
        self.db.execute(
            "UPDATE t_sample_point SET test_status = 'done' WHERE point_id = ?", (self.p1,)
        )
        self.db.execute(
            "UPDATE t_sample_point SET test_status = 'failed' WHERE point_id = ?", (self.p2,)
        )

        self.serving_dao = ServingCellDAO(self.db)
        for rsrp in (-80.0, -82.0):
            self.serving_dao.insert(
                {
                    "point_id": self.p1,
                    "sample_time": "2026-12-08 10:00:00",
                    "network_mode": "LTE",
                    "mcc": 460,
                    "mnc": "00",
                    "enb_id": 101,
                    "ci": 10101,
                    "pci": 100,
                    "tac": 1,
                    "earfcn_dl": 1300,
                    "band": "B3",
                    "bandwidth": 20.0,
                    "rsrp": rsrp,
                    "rsrq": -10.0,
                    "sinr": 15.0,
                    "rssi": -50.0,
                }
            )
        self.serving_dao.insert(
            {
                "point_id": self.p2,
                "sample_time": "2026-12-08 10:05:00",
                "network_mode": "LTE",
                "mcc": 460,
                "mnc": "00",
                "pci": 200,
                "earfcn_dl": 1300,
                "band": "B3",
                "rsrp": -100.0,
                "rsrq": -15.0,
                "sinr": 3.0,
            }
        )

        PerformanceDAO(self.db).upsert_by_point(
            {
                "point_id": self.p1,
                "ping_avg": 30.0,
                "ping_loss": 0.0,
                "download_speed": 50.0,
                "upload_speed": 10.0,
                "test_time": "2026-12-08 10:00:00",
            }
        )
        PerformanceDAO(self.db).upsert_by_point(
            {
                "point_id": self.p2,
                "ping_avg": 80.0,
                "ping_loss": 5.0,
                "download_speed": 5.0,
                "upload_speed": 2.0,
                "test_time": "2026-12-08 10:05:00",
            }
        )

        voice_dao = VoiceCallDAO(self.db)
        voice_dao.upsert_call(
            {
                "point_id": self.p1,
                "call_index": 1,
                "call_duration": 30.0,
                "call_quality": 4.5,
                "call_result": "connected",
                "test_time": "2026-12-08 10:01:00",
            }
        )
        voice_dao.upsert_call(
            {
                "point_id": self.p1,
                "call_index": 2,
                "call_duration": 0.0,
                "call_quality": None,
                "call_result": "dropped",
                "test_time": "2026-12-08 10:02:00",
            }
        )
        voice_dao.upsert_call(
            {
                "point_id": self.p2,
                "call_index": 1,
                "call_duration": 0.0,
                "call_quality": None,
                "call_result": "no_answer",
                "test_time": "2026-12-08 10:06:00",
            }
        )

        neighbor_dao = NeighborCellDAO(self.db)
        neighbor_dao.insert(
            {
                "point_id": self.p1,
                "sample_time": "2026-12-08 10:00:00",
                "pci": 101,
                "earfcn": 1300,
                "band": "B3",
                "rsrp": -90.0,
                "rsrq": -11.0,
                "priority": 1,
                "is_same_freq": 1,
                "is_handover_candidate": 1,
            }
        )
        neighbor_dao.insert(
            {
                "point_id": self.p2,
                "sample_time": "2026-12-08 10:05:00",
                "pci": 201,
                "earfcn": 1650,
                "band": "B3",
                "rsrp": -105.0,
                "rsrq": -16.0,
                "priority": 1,
                "is_same_freq": 0,
                "is_handover_candidate": 0,
            }
        )

        event_dao = RfEventDAO(self.db)
        event_dao.insert(
            {
                "project_id": self.pid,
                "point_id": self.p1,
                "event_time": "2026-12-08 10:03:00",
                "event_type": "weak_coverage",
                "event_detail": "RSRP 低于 -110",
                "rsrp_before": -110.0,
            }
        )
        event_dao.insert(
            {
                "project_id": self.pid,
                "point_id": self.p2,
                "event_time": "2026-12-08 10:07:00",
                "event_type": "pci_conflict",
                "event_detail": "PCI 200 冲突",
                "before_pci": 200,
                "after_pci": 201,
            }
        )
        self.query = QueryService(self.db)

    def test_query_results_are_dicts_and_export_accepts_real_rows(self) -> None:
        voices = self.query.voice_calls_by_project(self.pid)
        performance = self.query.performance_by_project(self.pid)
        self.assertTrue(voices and all(isinstance(row, dict) for row in voices))
        self.assertTrue(performance and all(isinstance(row, dict) for row in performance))

        project = dict(self.project_service.require_project(self.pid))
        aggregate = self.query.project_aggregate(self.pid)
        points = self.query.export_rows(self.pid)

        voice_path = self.out / "voices.csv"
        export_voice_csv(voice_path, voices)
        voice_text = voice_path.read_text(encoding="utf-8-sig")
        self.assertIn("接通", voice_text)
        self.assertIn("掉话", voice_text)
        self.assertIn("未接通", voice_text)
        self.assertIn("东侧靠窗", voice_text)
        self.assertNotIn("connected", voice_text)

        performance_path = self.out / "performance.csv"
        export_performance_csv(performance_path, performance)
        performance_text = performance_path.read_text(encoding="utf-8-sig")
        self.assertIn("P:001", performance_text)
        self.assertIn("东侧靠窗", performance_text)

        serving_path = self.out / "serving.csv"
        export_serving_csv(serving_path, self.query.export_serving_detail(self.pid, "1F"))
        self.assertIn("东侧靠窗", serving_path.read_text(encoding="utf-8-sig"))

        summary_path = self.out / "summary.csv"
        export_summary_csv(summary_path, points)
        summary_text = summary_path.read_text(encoding="utf-8-sig")
        self.assertIn("室内分布", summary_text)
        self.assertIn("东侧靠窗", summary_text)
        self.assertIn("重点覆盖", summary_text)
        self.assertNotIn("indoor", summary_text)

        html_text = build_report_html(project, aggregate, points, voices)
        self.assertIn("全工程", html_text)
        self.assertIn("接通", html_text)
        self.assertIn("东侧靠窗", html_text)
        self.assertIn("重点覆盖", html_text)
        floor_html = build_report_html(project, aggregate, points, voices, floor="1F")
        self.assertIn("楼层 1F", floor_html)
        pdf_path = self.out / "query-report.pdf"
        write_pdf_report(pdf_path, html_text)
        self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF"))

    def test_raw_sqlite_rows_do_not_break_exporters(self) -> None:
        """防御性回归：即使 DAO 未来又返回 sqlite3.Row，导出也不能 AttributeError。"""
        raw_voices = self.db.query_all("SELECT * FROM t_voice_call_test ORDER BY call_id")
        header, rows = rows_for_csv(raw_voices, VOICE_COLUMNS)
        self.assertEqual(header[0], "工程编号")
        self.assertEqual(len(rows), 3)
        self.assertIn("接通", rows[0])

        path = self.out / "raw-voices.csv"
        export_voice_csv(path, raw_voices)
        self.assertIn("掉话", path.read_text(encoding="utf-8-sig"))

    def test_floor_filter_applies_to_all_exports(self) -> None:
        self.assertEqual(len(self.query.export_rows(self.pid)), 2)
        floor_points = self.query.export_rows(self.pid, "1F")
        self.assertEqual([row["point_name"] for row in floor_points], ["会议室"])

        self.assertEqual(len(self.query.voice_calls_by_project(self.pid)), 3)
        self.assertEqual(len(self.query.voice_calls_by_project(self.pid, "1F")), 2)
        self.assertEqual(len(self.query.performance_by_project(self.pid, "1F")), 1)
        self.assertEqual(len(self.query.export_serving_detail(self.pid, "1F")), 2)
        self.assertEqual(len(self.query.export_neighbor_detail(self.pid, "1F")), 1)
        self.assertEqual(len(self.query.export_event_detail(self.pid, "1F")), 1)

        aggregate = self.query.project_aggregate(self.pid, "1F")
        self.assertEqual(aggregate["points"]["total"], 1)
        self.assertEqual(aggregate["serving"]["record_cnt"], 2)
        self.assertEqual(aggregate["performance"]["tested_point_cnt"], 1)
        self.assertEqual(aggregate["events"], {"weak_coverage": 1})

    def test_neighbor_and_event_csv_have_chinese_labels(self) -> None:
        neighbor_path = self.out / "neighbors.csv"
        export_neighbor_csv(
            neighbor_path, self.query.export_neighbor_detail(self.pid, "1F")
        )
        neighbor_text = neighbor_path.read_text(encoding="utf-8-sig")
        self.assertIn("工程编号", neighbor_text)
        self.assertIn("同频", neighbor_text)
        self.assertIn("是", neighbor_text)
        self.assertIn("东侧靠窗", neighbor_text)

        event_path = self.out / "events.csv"
        export_event_csv(event_path, self.query.export_event_detail(self.pid, "1F"))
        event_text = event_path.read_text(encoding="utf-8-sig")
        self.assertIn("弱覆盖", event_text)
        self.assertIn("东侧靠窗", event_text)
        self.assertNotIn("weak_coverage", event_text)


    def test_detailed_report_consumes_query_service_output(self) -> None:
        """真实查询结果 → 详细报告：点位、图表与逐点章节都能落地。"""
        from gui.report_document import build_detailed_report

        project = dict(self.project_service.require_project(self.pid))
        aggregate = self.query.project_aggregate(self.pid)
        points = [dict(row) for row in self.query.point_list(self.pid)]
        serving = {
            int(point["point_id"]): self.query.serving_records(int(point["point_id"]))
            for point in points
        }
        neighbors = {
            int(point["point_id"]): self.query.neighbor_records(int(point["point_id"]))
            for point in points
        }
        events = {
            int(point["point_id"]): self.query.point_events(int(point["point_id"]))
            for point in points
        }
        voices = {
            int(point["point_id"]): self.query.voice_calls(int(point["point_id"]))
            for point in points
        }
        performance = {
            int(point["point_id"]): self.query.performance(int(point["point_id"]))
            for point in points
            if self.query.performance(int(point["point_id"])) is not None
        }
        report = build_detailed_report(
            project=project,
            points=points,
            aggregate=aggregate,
            serving_by_point=serving,
            neighbor_by_point=neighbors,
            event_by_point=events,
            performance_by_point=performance,
            voice_by_point=voices,
        )
        html = report.html
        self.assertIn("三、逐点位详情", html)
        self.assertIn("四、总体统计图表", html)
        self.assertNotIn("五、室内热力图", html)
        self.assertIn("会议室", html)
        self.assertIn("走廊", html)
        self.assertIn("东侧靠窗", html)
        self.assertIn("弱覆盖", html)
        self.assertIn("接通", html)
        for key in ("point_1_rsrp", "point_1_sinr", "chart_rsrp_hist", "chart_events"):
            self.assertIn(key, report.resources)
        pdf_path = self.out / "detailed-query.pdf"
        write_pdf_report(pdf_path, html, report.resources)
        self.assertGreater(pdf_path.stat().st_size, 3000)

        floor_points = self.query.point_list(self.pid, "1F")
        self.assertEqual(len(floor_points), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
