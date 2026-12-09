"""GNSS 定位/卫星：APK JSON -> 采样指标 -> 入库 -> 查询/导出 全链路测试。"""

from __future__ import annotations

import os
import unittest
from datetime import datetime

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:  # pragma: no cover - 环境相关
    from PyQt5.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    QApplication = None  # type: ignore[assignment]

try:  # pragma: no cover - 环境相关
    from gui.exporters import GNSS_COLUMNS, GNSS_SATELLITE_COLUMNS, rows_for_csv
except ImportError:  # pragma: no cover
    GNSS_COLUMNS = None  # type: ignore[assignment]
    GNSS_SATELLITE_COLUMNS = None  # type: ignore[assignment]
    rows_for_csv = None  # type: ignore[assignment]

from collector.merge import SampleMetrics, build_gnss
from collector.parsers.cellinfo_json import parse_cell_dump
from db.dao.sample_point_dao import SamplePointDAO
from db.models import GnssSample, GnssSatellite, ServingCell
from services.monitor_service import LiveSnapshot
from services.query_service import QueryService
from services.sample_service import SampleResult, SampleResultService
from tests.collector_fixtures import load_fixture
from tests.db_base import DatabaseTestCase

CAPTURED = datetime(2026, 12, 7, 12, 0, 0)
SAMPLE_TIME = "2026-12-07 12:00:00"


def fixture_dump():
    dump = parse_cell_dump(load_fixture("cellinfo_dump.json"), CAPTURED)
    assert dump is not None and dump.gnss is not None
    return dump


def gnss_row(point_id: int, **overrides) -> GnssSample:
    data = {
        "point_id": point_id,
        "sample_time": SAMPLE_TIME,
        "provider": "gps",
        "latitude": 30.123456,
        "longitude": 120.123456,
        "altitude": 12.3,
        "accuracy_h": 4.0,
        "accuracy_v": 8.0,
        "speed": 0.0,
        "bearing": 27.0,
        "satellite_count": 20,
        "used_in_fix": 12,
        "max_cn0": 42.0,
        "mean_cn0": 32.0,
        "fix_time": "2026-12-07 11:59:58",
        "age_s": 2.1,
        "source": "apk",
    }
    data.update(overrides)
    return GnssSample(**data)


def satellites() -> list[GnssSatellite]:
    return [
        GnssSatellite(
            constellation="gps", svid=3, cn0=41.0, elevation=45.0, azimuth=123.0,
            used_in_fix=1,
        ),
        GnssSatellite(
            constellation="beidou", svid=12, cn0=38.0, elevation=60.0, azimuth=210.0,
            used_in_fix=1,
        ),
        GnssSatellite(
            constellation="glonass", svid=8, cn0=30.0, elevation=20.0, azimuth=300.0,
            used_in_fix=0,
        ),
    ]


def serving_row(point_id: int) -> ServingCell:
    return ServingCell(
        point_id=point_id,
        sample_time=SAMPLE_TIME,
        network_mode="LTE",
        pci=42,
        earfcn_dl=39148,
        band="B40",
        rsrp=-91.0,
        rsrq=-7.0,
        sinr=24.0,
    )


class BuildGnssTest(unittest.TestCase):
    def test_metrics_carry_gnss_from_apk_dump(self) -> None:
        dump = fixture_dump()
        metrics = SampleMetrics(index=0, captured_at=CAPTURED)
        from collector.merge import _apply_cell_dump

        _apply_cell_dump(metrics, dump)
        assert metrics.gnss is not None
        self.assertTrue(metrics.gnss.has_fix)
        self.assertEqual(metrics.as_dict()["gnss"]["latitude"], 30.123456)

    def test_build_gnss_uses_last_fix_and_expands_satellites(self) -> None:
        dump = fixture_dump()
        first = SampleMetrics(index=0, captured_at=CAPTURED, gnss=dump.gnss)
        later_fix = dump.gnss
        assert later_fix is not None
        later_fix.latitude = 30.2
        later_fix.longitude = 120.2
        later = SampleMetrics(
            index=1, captured_at=datetime(2026, 12, 7, 12, 0, 5), gnss=later_fix
        )
        row, sats = build_gnss([first, later], point_id=7)
        assert row is not None
        self.assertEqual(row.point_id, 7)
        self.assertAlmostEqual(row.latitude or 0.0, 30.2)
        self.assertEqual(row.sample_time, "2026-12-07 12:00:05")
        self.assertEqual(len(sats), 3)
        self.assertEqual(sats[1].constellation, "beidou")
        self.assertEqual(sats[2].used_in_fix, 0)

    def test_build_gnss_returns_none_without_fix_or_satellites(self) -> None:
        row, sats = build_gnss([SampleMetrics(index=0, captured_at=CAPTURED)], point_id=1)
        self.assertIsNone(row)
        self.assertEqual(sats, [])

    def test_stale_cached_fix_is_ignored(self) -> None:
        gnss = fixture_dump().gnss
        assert gnss is not None
        gnss.age_s = 1000.0
        row, sats = build_gnss(
            [SampleMetrics(index=0, captured_at=CAPTURED, gnss=gnss)], point_id=3
        )
        self.assertIsNone(row)
        self.assertEqual(sats, [])

    def test_live_snapshot_gnss_texts(self) -> None:
        gnss = fixture_dump().gnss
        snapshot = LiveSnapshot(
            serial="ABC", captured_at="2026-12-07 12:00:00", gnss=gnss
        )
        self.assertTrue(snapshot.gnss_fix)
        self.assertEqual(snapshot.gnss_coordinate_text, "30.123456, 120.123456")
        self.assertEqual(snapshot.gnss_satellite_text, "12/20")
        self.assertIn("dBHz", snapshot.gnss_cn0_text)
        self.assertEqual(snapshot.gnss_provider_text, "gps")
        self.assertIn("北斗", snapshot.constellation_summary())
        self.assertIn("30.123456", snapshot.gnss_status_text)
        self.assertEqual(snapshot.gnss_source, "apk")
        self.assertEqual(snapshot.gnss_source_text, "辅助 APK")

        gnss.source = "service"
        live = LiveSnapshot(serial="ABC", captured_at="2026-12-07 12:00:00", gnss=gnss)
        self.assertEqual(live.gnss_source_text, "手机持续定位")
        self.assertIn("持续定位", live.gnss_status_text)
        self.assertIn("30.123456", live.gnss_status_text)

        empty = LiveSnapshot(serial="ABC", captured_at="2026-12-07 12:00:00")
        self.assertFalse(empty.gnss_fix)
        self.assertIn("未采集", empty.gnss_status_text)
        self.assertEqual(empty.constellation_summary(), "—")


class GnssPersistenceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.create_project("P-GNSS", site_name="定位站点")
        self.point_id = self.add_point(self.project_id, "1F", "大堂")
        self.service = SampleResultService(self.db)
        self.query = QueryService(self.db)

    def _commit(self, gnss=None, sats=(), replace: bool = True):
        return self.service.commit_sample_result(
            SampleResult(
                point_id=self.point_id,
                sample_time=SAMPLE_TIME,
                serving=[serving_row(self.point_id)],
                gnss=gnss,
                satellites=list(sats),
            ),
            replace=replace,
            mark_done=False,
        )

    def test_commit_writes_fix_and_satellites(self) -> None:
        commit = self._commit(gnss_row(self.point_id), satellites())
        self.assertEqual(commit["gnss_cnt"], 1)
        self.assertEqual(commit["satellite_cnt"], 3)

        row = self.query.point_gnss(self.point_id)
        assert row is not None
        self.assertEqual(row["provider"], "gps")
        self.assertAlmostEqual(row["latitude"], 30.123456)
        self.assertAlmostEqual(row["longitude"], 120.123456)
        self.assertEqual(row["satellite_count"], 20)
        self.assertEqual(row["used_in_fix"], 12)

        detail = self.query.point_gnss_satellites(self.point_id)
        self.assertEqual(len(detail), 3)
        # 参与定位的排前面，其次按 CN0 降序
        self.assertEqual(detail[0]["constellation"], "gps")
        self.assertEqual(detail[1]["constellation"], "beidou")
        self.assertEqual(detail[1]["svid"], 12)

        stats = self.query.point_gnss_constellations(self.point_id)
        self.assertEqual(
            {item["constellation"] for item in stats}, {"gps", "beidou", "glonass"}
        )
        self.assertEqual(sum(int(item["sat_cnt"]) for item in stats), 3)

    def test_recommit_replaces_previous_fix_even_with_replace_false(self) -> None:
        self._commit(gnss_row(self.point_id), satellites())
        self._commit(
            gnss_row(self.point_id, latitude=31.0, longitude=121.0, satellite_count=8),
            satellites()[:1],
            replace=False,
        )
        self.assertEqual(int(self.db.query_scalar("SELECT COUNT(*) FROM t_gnss_sample")), 1)
        self.assertEqual(int(self.db.query_scalar("SELECT COUNT(*) FROM t_gnss_satellite")), 1)
        row = self.query.point_gnss(self.point_id)
        assert row is not None
        self.assertAlmostEqual(row["latitude"], 31.0)
        self.assertEqual(row["satellite_count"], 8)

    def test_recommit_without_fix_clears_stale_location(self) -> None:
        self._commit(gnss_row(self.point_id), satellites())
        self._commit(None)
        self.assertEqual(int(self.db.query_scalar("SELECT COUNT(*) FROM t_gnss_sample")), 0)
        self.assertEqual(int(self.db.query_scalar("SELECT COUNT(*) FROM t_gnss_satellite")), 0)
        self.assertIsNone(self.query.point_gnss(self.point_id))
        self.assertIsNone(self.query.point_list(self.project_id)[0]["gnss_latitude"])

    def test_point_list_dao_carries_latest_gps_coordinate(self) -> None:
        """点位列表直接查 t_sample_point，也要带出最新一条 GPS 坐标（列表展示用）。"""
        dao = SamplePointDAO(self.db)
        self.assertIsNone(dao.list_by_project(self.project_id)[0]["gnss_latitude"])

        self._commit(gnss_row(self.point_id), satellites())
        row = dao.list_by_project(self.project_id)[0]
        self.assertAlmostEqual(row["gnss_latitude"], 30.123456)
        self.assertAlmostEqual(row["gnss_longitude"], 120.123456)
        self.assertEqual(row["gnss_satellite_count"], 20)
        self.assertEqual(row["gnss_sample_time"], SAMPLE_TIME)

        self._commit(
            gnss_row(self.point_id, latitude=31.5, longitude=121.5), satellites()[:1]
        )
        row = dao.list_by_project(self.project_id)[0]
        self.assertAlmostEqual(row["gnss_latitude"], 31.5)

        self._commit(None)
        self.assertIsNone(dao.list_by_project(self.project_id)[0]["gnss_latitude"])

    def test_delete_point_cascades_gnss_rows(self) -> None:
        self._commit(gnss_row(self.point_id), satellites())
        self.db.execute("DELETE FROM t_sample_point WHERE point_id = ?", (self.point_id,))
        self.assertEqual(int(self.db.query_scalar("SELECT COUNT(*) FROM t_gnss_sample")), 0)
        self.assertEqual(int(self.db.query_scalar("SELECT COUNT(*) FROM t_gnss_satellite")), 0)

    def test_invalid_coordinates_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._commit(gnss_row(self.point_id, latitude=120.0))
        self.assertEqual(int(self.db.query_scalar("SELECT COUNT(*) FROM t_gnss_sample")), 0)

    def test_query_and_exports_include_gnss_columns(self) -> None:
        self._commit(gnss_row(self.point_id), satellites())
        points = self.query.point_list(self.project_id)
        self.assertAlmostEqual(points[0]["gnss_latitude"], 30.123456)
        self.assertEqual(points[0]["gnss_used"], 12)

        export_rows = self.query.export_rows(self.project_id)
        self.assertAlmostEqual(export_rows[0]["gnss_longitude"], 120.123456)

        gnss_rows = self.query.export_gnss_detail(self.project_id)
        self.assertEqual(len(gnss_rows), 1)
        self.assertEqual(gnss_rows[0]["project_no"], "P-GNSS")
        self.assertAlmostEqual(gnss_rows[0]["latitude"], 30.123456)
        self.assertEqual(self.query.export_gnss_detail(self.project_id, "2F"), [])

        satellite_rows = self.query.export_gnss_satellite_detail(self.project_id)
        self.assertEqual(len(satellite_rows), 3)
        self.assertEqual(satellite_rows[0]["constellation"], "gps")
        self.assertEqual(
            len(self.query.export_gnss_satellite_detail(self.project_id, "1F")), 3
        )


@unittest.skipUnless(GNSS_COLUMNS is not None, "PyQt5 未安装，跳过导出列测试")
class GnssExporterTest(unittest.TestCase):
    def test_gnss_columns_labels_and_uncollected(self) -> None:
        header, rows = rows_for_csv(
            [
                {
                    "latitude": 30.1,
                    "longitude": 120.2,
                    "used_in_fix": 1,
                    "satellite_count": 20,
                }
            ],
            GNSS_COLUMNS,
        )
        self.assertIn("纬度", header)
        self.assertIn("30.1", rows[0])
        self.assertIn("是", rows[0])

        _header, empty_rows = rows_for_csv([{}], GNSS_COLUMNS)
        self.assertIn("未采集", empty_rows[0])

    def test_satellite_columns_use_chinese_constellation(self) -> None:
        header, rows = rows_for_csv(
            [{"constellation": "beidou", "svid": 12, "used_in_fix": 0}],
            GNSS_SATELLITE_COLUMNS,
        )
        self.assertIn("星座", header)
        self.assertIn("北斗", rows[0])
        self.assertIn("否", rows[0])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

