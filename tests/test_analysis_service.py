"""分析 / 实时监测服务测试：趋势顺序、问题点位、邻区排序、事件入库。"""

from __future__ import annotations

import unittest
from datetime import datetime
from types import SimpleNamespace

from collector.events import EventConfig
from collector.merge import NeighborSample, SampleMetrics
from db.dao.rf_event_dao import RfEventDAO
from db.models import (
    NeighborCell,
    PerformanceTest,
    RfEvent,
    ServingCell,
    VoiceCallTest,
)
from services.analysis_service import AnalysisService
from services.monitor_service import MonitorService, is_strong_interferer
from services.sample_service import SampleResult, SampleResultService
from tests.db_base import DatabaseTestCase


def build_result(
    point_id: int,
    *,
    sample_time: str,
    rsrp: float,
    sinr: float,
    tx_power: float = -20.0,
    call_result: str | None = None,
) -> SampleResult:
    return SampleResult(
        point_id=point_id,
        sample_time=sample_time,
        serving=[
            ServingCell(
                sample_time=sample_time,
                pci=42,
                earfcn_dl=1300,
                band="B3",
                bandwidth=15.0,
                rsrp=rsrp,
                rsrq=-10.0,
                sinr=sinr,
                tx_power=tx_power,
                sample_count=1,
            )
        ],
        neighbors=[NeighborCell(pci=43, earfcn=1300, rsrp=rsrp - 5, is_same_freq=1)],
        performance=PerformanceTest(
            ping_avg=30.0, ping_loss=0.0, upload_speed=5.0, download_speed=20.0, test_time=sample_time
        ),
        voice_calls=(
            [
                VoiceCallTest(
                    call_duration=10.0,
                    call_quality=1.0,
                    call_result=call_result,
                    test_time=sample_time,
                )
            ]
            if call_result
            else []
        ),
        events=(
            [RfEvent(event_time=sample_time, event_type="weak_coverage", event_detail='{"label":"弱覆盖"}')]
            if rsrp <= -105
            else []
        ),
    )


class AnalysisServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = AnalysisService(self.db)
        self.samples = SampleResultService(self.db)
        self.project_id = self.create_project("P-ANA")
        self.weak = self.add_point(self.project_id, "1F", "电梯口")
        self.good = self.add_point(self.project_id, "2F", "会议室")
        self.samples.commit_sample_result(
            build_result(
                self.weak,
                sample_time="2026-01-01 10:00:00",
                rsrp=-110.0,
                sinr=-2.0,
                call_result="no_answer",
            )
        )
        self.samples.commit_sample_result(
            build_result(
                self.good,
                sample_time="2026-01-01 10:05:00",
                rsrp=-80.0,
                sinr=18.0,
                call_result="connected",
            )
        )

    def test_trend_is_time_ordered_and_filterable(self) -> None:
        series = self.service.trend(self.project_id, metric="rsrp")
        self.assertEqual(list(series.values), [-110.0, -80.0])
        self.assertEqual(series.valid_count, 2)
        self.assertEqual(series.average, -95.0)
        self.assertEqual(series.minimum, -110.0)
        self.assertIn("均值 -95.0 dBm", series.summary())

        floor_series = self.service.trend(self.project_id, metric="sinr", floor="2F")
        self.assertEqual(list(floor_series.values), [18.0])
        point_series = self.service.trend(self.project_id, metric="tx_power", point_id=self.weak)
        self.assertEqual(list(point_series.values), [-20.0])
        self.assertEqual(self.service.floor_options(self.project_id), ["1F", "2F"])
        self.assertEqual(len(self.service.point_options(self.project_id, "1F")), 1)

    def test_trend_rejects_bad_metric_and_project(self) -> None:
        with self.assertRaises(ValueError):
            self.service.trend(self.project_id, metric="unknown")
        with self.assertRaises(Exception):
            self.service.trend(9999)

    def test_problem_points_flags_weak_interference_and_call_fail(self) -> None:
        points = self.service.problem_points(self.project_id)
        self.assertEqual(len(points), 1)
        point = points[0]
        self.assertEqual(point.point_id, self.weak)
        self.assertIn("弱覆盖", point.issues)
        self.assertIn("高干扰", point.issues)
        self.assertIn("通话失败", point.issues)
        self.assertEqual(point.call_fail_cnt, 1)
        self.assertGreaterEqual(point.event_cnt, 1)
        self.assertEqual(point.severity, 3)
        self.assertIn("弱覆盖", point.as_row()[0])

    def test_event_timeline_and_describe(self) -> None:
        rows = self.service.event_timeline(self.project_id)
        self.assertEqual(len(rows), 1)
        label, message = self.service.describe_event(rows[0])
        self.assertEqual(label, "弱覆盖")
        self.assertEqual(rows[0]["floor"], "1F")
        self.assertEqual(self.service.describe_event({"event_type": "other", "event_detail": "bad"})[0], "其他")


class FakeDeviceService:
    def __init__(self, metrics: SampleMetrics) -> None:
        self.metrics_value = metrics

    def list_entries(self):
        return [SimpleNamespace(serial="FakeSerial", state="device", is_wireless=False)]

    def metrics(self, _serial: str, *, cell_dump=None) -> SampleMetrics:
        return self.metrics_value


class MonitorServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.create_project("P-MON")
        self.point_id = self.add_point(self.project_id, "1F", "大堂")
        metrics = SampleMetrics(
            index=0,
            captured_at=datetime(2026, 1, 1, 10, 0, 0),
            valid=True,
            in_service=True,
            rsrp=-110.0,
            rsrq=-12.0,
            sinr=-2.0,
            rssi=-80.0,
            pci=42,
            earfcn=1300,
            band="B3",
            bandwidth=15.0,
            ta=12,
            call_state=0,
            neighbors=[
                NeighborSample(pci=43, earfcn=1300, rsrp=-90.0, rsrq=-8.0),
                NeighborSample(pci=50, earfcn=1300, rsrp=-100.0, rsrq=-10.0),
            ],
        )
        self.device = FakeDeviceService(metrics)
        self.service = MonitorService(
            self.db,
            self.device,  # type: ignore[arg-type]
            event_config=EventConfig(weak_rsrp=-105.0, weak_release_rsrp=-100.0, cooldown_s=0.0),
        )

    def test_snapshot_sorts_neighbors_and_flags_interference(self) -> None:
        snapshot = self.service.sample(project_id=self.project_id, point_id=self.point_id)
        self.assertEqual(snapshot.serial, "FakeSerial")
        self.assertEqual([item.rsrp for item in snapshot.neighbors], [-90.0, -100.0])
        self.assertTrue(snapshot.neighbors[0].same_freq)
        self.assertTrue(snapshot.neighbors[0].strong_interference)
        self.assertEqual(snapshot.call_label, "空闲")
        self.assertEqual(snapshot.in_service_text, "已驻网")
        self.assertEqual(snapshot.bandwidth_text, "15 MHz")
        self.assertEqual(snapshot.events[0].label, "弱覆盖")
        self.assertEqual(RfEventDAO(self.db).count("project_id = ?", (self.project_id,)), 1)

    def test_second_sample_does_not_duplicate_event(self) -> None:
        self.service.sample(project_id=self.project_id, point_id=self.point_id)
        snapshot = self.service.sample(project_id=self.project_id, point_id=self.point_id)
        self.assertEqual(snapshot.events, ())
        self.assertEqual(RfEventDAO(self.db).count("project_id = ?", (self.project_id,)), 1)

    def test_strong_interferer_rules(self) -> None:
        self.assertTrue(is_strong_interferer(-90.0, -95.0, 3.0, 1300, 1300))
        self.assertTrue(is_strong_interferer(-90.0, -88.0, 15.0, 1300, 1300))
        self.assertFalse(is_strong_interferer(-100.0, -95.0, 3.0, 1300, 1300))
        self.assertFalse(is_strong_interferer(-90.0, -95.0, 3.0, 1300, 1650))
        self.assertFalse(is_strong_interferer(None, -95.0, 3.0, 1300, 1300))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

