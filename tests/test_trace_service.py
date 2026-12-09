"""测试会话 / 逐样本轨迹服务测试（schema v5）。"""

from __future__ import annotations

import json
import unittest
from datetime import datetime
from types import SimpleNamespace

from collector.merge import NeighborSample, SampleMetrics
from collector.parsers.cellinfo_json import GnssFix
from db.dao.sample_trace_dao import SampleTraceDAO
from db.exceptions import RecordNotFoundError
from db.models import RfEvent
from services.trace_service import TraceCollectionService
from tests.db_base import DatabaseTestCase


def make_sample(
    index: int = 0,
    *,
    rsrp: float = -95.0,
    with_fix: bool = True,
) -> SampleMetrics:
    gnss = None
    if with_fix:
        gnss = GnssFix(
            ok=True,
            provider="gps",
            latitude=30.1 + index * 1e-5,
            longitude=120.2 + index * 1e-5,
            altitude=12.5,
            accuracy_h=4.0,
            accuracy_v=8.0,
            speed=1.2,
            bearing=90.0,
            satellite_count=18,
            used_in_fix=11,
        )
    return SampleMetrics(
        index=index,
        captured_at=datetime(2026, 12, 9, 9, 0, index % 60),
        valid=True,
        in_service=True,
        rsrp=rsrp,
        rsrq=-10.0,
        sinr=12.0,
        rssi=-60.0,
        level=3,
        pci=42,
        ci=139814401,
        enb_id=546150,
        tac=5941,
        earfcn=1300,
        band="B3",
        bandwidth=15.0,
        plmn="46001",
        gnss=gnss,
        neighbors=[
            NeighborSample(pci=43, earfcn=1300, rsrp=-105.0, rsrq=-12.0),
            NeighborSample(pci=44, earfcn=38950, rsrp=-110.0),
        ],
    )


class FakeCollector:
    """只回调逐样本钩子，不碰 adb / 原始采样表。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def collect_point(self, point_id: int, **kwargs):
        self.calls.append({"point_id": point_id, **kwargs})
        callback = kwargs.get("sample_callback")
        for index in range(2):
            sample = make_sample(index, rsrp=-90.0 - index)
            events = []
            if index == 0:
                events = [
                    RfEvent(
                        point_id=point_id,
                        event_time="2026-12-09 09:00:00",
                        event_type="weak_coverage",
                        event_detail="RSRP=-95dBm",
                    )
                ]
            if callback is not None:
                callback(sample, events)
        return SimpleNamespace(
            summary=lambda: "模拟采集完成：2 条轨迹",
            valid_samples=2,
            requested_samples=2,
        )
class TraceCollectionServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.create_project("P-TRACE")
        self.point_id = self.add_point(self.project_id, "1F", "大厅")
        self.other_project = self.create_project("P-OTHER")
        self.other_point = self.add_point(self.other_project, "1F", "别处")
        self.collector = FakeCollector()
        self.service = TraceCollectionService(self.db, collect_service=self.collector)
        self.trace_dao = SampleTraceDAO(self.db)

    # ------------------------------------------------------------------
    # 会话状态机
    # ------------------------------------------------------------------
    def test_session_lifecycle_and_transition_guards(self) -> None:
        session_id = self.service.start_session(self.project_id, "第一轮", transport="adb")
        row = self.service.get_session(session_id)
        assert row is not None
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["transport"], "adb")
        self.assertEqual(row["session_name"], "第一轮")
        self.assertEqual(self.service.running_session(self.project_id)["session_id"], session_id)

        with self.assertRaises(ValueError):
            self.service.start_session(self.project_id, "重复运行")
        self.assertEqual(self.service.ensure_session(self.project_id, "复用"), session_id)

        self.assertEqual(self.service.pause_session(session_id), 1)
        self.assertEqual(self.service.get_session(session_id)["status"], "paused")
        with self.assertRaises(ValueError):
            self.service.record_sample(
                session_id,
                self.project_id,
                self.point_id,
                make_sample(),
            )

        self.assertEqual(self.service.resume_session(session_id), 1)
        self.assertEqual(self.service.get_session(session_id)["status"], "running")
        self.assertIsNone(self.service.get_session(session_id)["end_time"])

        self.assertEqual(self.service.finish_session(session_id), 1)
        finished = self.service.get_session(session_id)
        assert finished is not None
        self.assertEqual(finished["status"], "finished")
        self.assertIsNotNone(finished["end_time"])
        self.assertIsNone(self.service.running_session(self.project_id))
        with self.assertRaises(ValueError):
            self.service.finish_session(session_id)
        with self.assertRaises(ValueError):
            self.service.record_sample(
                session_id,
                self.project_id,
                self.point_id,
                make_sample(),
            )

    def test_abort_and_project_validation(self) -> None:
        with self.assertRaises(RecordNotFoundError):
            self.service.start_session(9999, "不存在")
        with self.assertRaises(ValueError):
            self.service.start_session(self.project_id, "非法来源", transport="usb")
        session_id = self.service.start_session(self.project_id, "中止会话")
        self.service.finish_session(session_id, status="aborted", remark="设备断开")
        row = self.service.get_session(session_id)
        assert row is not None
        self.assertEqual(row["status"], "aborted")
        self.assertEqual(row["remark"], "设备断开")

    # ------------------------------------------------------------------
    # 快照落库
    # ------------------------------------------------------------------
    def test_record_sample_writes_rf_gnss_neighbor_and_event_json(self) -> None:
        session_id = self.service.start_session(self.project_id, "快照")
        event = RfEvent(
            point_id=self.point_id,
            event_time="2026-12-09 09:00:00",
            event_type="weak_coverage",
            event_detail="RSRP=-95dBm",
            before_pci=42,
            after_pci=42,
            rsrp_before=-95.0,
        )
        trace_id = self.service.record_sample(
            session_id,
            self.project_id,
            self.point_id,
            make_sample(0),
            [event],
        )
        row = self.trace_dao.get(trace_id)
        assert row is not None
        self.assertEqual(row["session_id"], session_id)
        self.assertEqual(row["project_id"], self.project_id)
        self.assertEqual(row["point_id"], self.point_id)
        self.assertEqual(row["sample_time"], "2026-12-09 09:00:00")
        self.assertEqual(row["pci"], 42)
        self.assertEqual(row["ci"], 139814401)
        self.assertEqual(row["earfcn"], 1300)
        self.assertAlmostEqual(row["latitude"], 30.1)
        self.assertAlmostEqual(row["longitude"], 120.2)
        self.assertAlmostEqual(row["accuracy_h"], 4.0)

        neighbors = json.loads(row["neighbors_json"])
        self.assertEqual(len(neighbors), 2)
        self.assertEqual(neighbors[0]["pci"], 43)
        self.assertEqual(neighbors[0]["is_same_freq"], 1)
        self.assertEqual(neighbors[1]["is_same_freq"], 0)
        events = json.loads(row["events_json"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "weak_coverage")
        raw = json.loads(row["raw_json"])
        self.assertEqual(raw["pci"], 42)
        self.assertEqual(len(raw["neighbors"]), 2)
        self.assertEqual(len(raw["events"]), 1)
        self.assertIn("operator", raw)

        self.assertEqual(self.service.get_session(session_id)["sample_count"], 1)
        summary = self.service.session_summary(session_id)
        assert summary is not None
        self.assertEqual(summary["trace_count"], 1)
        self.assertEqual(summary["point_count"], 1)
        self.assertAlmostEqual(summary["rsrp_avg"], -95.0)

    def test_without_gnss_fix_keeps_coordinates_null(self) -> None:
        session_id = self.service.start_session(self.project_id, "无定位")
        trace_id = self.service.record_sample(
            session_id,
            self.project_id,
            self.point_id,
            make_sample(0, with_fix=False),
        )
        row = self.trace_dao.get(trace_id)
        assert row is not None
        self.assertIsNone(row["latitude"])
        self.assertIsNone(row["longitude"])
        raw = json.loads(row["raw_json"])
        self.assertIsNone(raw["gnss"])

    # ------------------------------------------------------------------
    # 采集入口 / 维护
    # ------------------------------------------------------------------
    def test_collect_point_writes_each_sample_and_syncs_count(self) -> None:
        session_id = self.service.start_session(self.project_id, "采集")
        outcome = self.service.collect_point(
            session_id,
            self.point_id,
            count=2,
            interval_ms=500,
        )
        self.assertEqual(outcome.valid_samples, 2)
        self.assertEqual(len(self.collector.calls), 1)
        call = self.collector.calls[0]
        self.assertEqual(call["point_id"], self.point_id)
        self.assertEqual(call["count"], 2)
        self.assertEqual(call["interval_ms"], 500)
        self.assertTrue(callable(call["sample_callback"]))

        rows = self.service.list_traces(session_id)
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["rsrp"] for row in rows], [-90.0, -91.0])
        self.assertEqual(json.loads(rows[0]["events_json"])[0]["event_type"], "weak_coverage")
        self.assertEqual(self.service.get_session(session_id)["sample_count"], 2)
        self.assertEqual(self.service.session_summary(session_id)["trace_count"], 2)

    def test_collect_rejects_paused_session_and_other_project_point(self) -> None:
        session_id = self.service.start_session(self.project_id, "采集校验")
        self.service.pause_session(session_id)
        with self.assertRaises(ValueError):
            self.service.collect_point(session_id, self.point_id)
        self.service.resume_session(session_id)
        with self.assertRaises(ValueError):
            self.service.collect_point(session_id, self.other_point)
        with self.assertRaises(RecordNotFoundError):
            self.service.collect_point(session_id, 9999)

    def test_record_rejects_point_from_other_project(self) -> None:
        session_id = self.service.start_session(self.project_id, "工程校验")
        with self.assertRaises(ValueError):
            self.service.record_sample(
                session_id,
                self.project_id,
                self.other_point,
                make_sample(),
            )

    def test_finished_session_can_be_deleted_with_traces(self) -> None:
        session_id = self.service.start_session(self.project_id, "待删除")
        self.service.record_sample(
            session_id,
            self.project_id,
            self.point_id,
            make_sample(),
        )
        with self.assertRaises(ValueError):
            self.service.delete_session(session_id)
        self.service.finish_session(session_id)
        self.assertEqual(self.service.delete_session(session_id), 1)
        self.assertEqual(self.trace_dao.count_by_session(session_id), 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

