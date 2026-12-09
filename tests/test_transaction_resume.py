"""单采样点事务原子性 + 断点续测测试（模拟第 3 点之后软件崩溃）。

验证目标：
1. 一个采样点的全部数据一次提交，失败整体回滚，不留脏数据；
2. 失败点位单独提交 failed 状态，重新打开软件后仍能续测；
3. 已完成的点位数据在崩溃后保持完好。
"""

from __future__ import annotations

import unittest
from unittest import mock

from db.dao.neighbor_cell_dao import NeighborCellDAO
from db.dao.performance_dao import PerformanceDAO
from db.dao.rf_event_dao import RfEventDAO
from db.dao.serving_cell_dao import ServingCellDAO
from db.dao.voice_call_dao import VoiceCallDAO
from db.database import DatabaseManager
from db.exceptions import RecordNotFoundError
from db.models import (
    NeighborCell,
    PerformanceTest,
    RfEvent,
    ServingCell,
    VoiceCallTest,
)
from services.query_service import QueryService
from services.sample_service import SampleResult, SampleResultService
from tests.db_base import DatabaseTestCase


def build_result(point_id: int, rsrp: float = -85.0, download: float = 40.0) -> SampleResult:
    return SampleResult(
        point_id=point_id,
        serving=[
            ServingCell(
                pci=100,
                mcc=460,
                mnc="00",
                ci=1001,
                enb_id=10,
                earfcn_dl=1650,
                band="B3",
                bandwidth=20.0,
                rsrp=rsrp,
                rsrq=-9.0,
                sinr=15.0,
                mac_throughput=download,
                dl_modulation="64QAM",
                mimo_rank=2,
                bler=0.02,
                sample_count=1,
            )
        ],
        neighbors=[
            NeighborCell(pci=101, earfcn=1650, rsrp=-95.0, is_same_freq=1, is_handover_candidate=1),
            NeighborCell(pci=250, earfcn=37900, rsrp=-105.0, is_same_freq=0),
        ],
        performance=PerformanceTest(
            ping_avg=28.0, ping_loss=0.0, upload_speed=12.0, download_speed=download
        ),
        voice_calls=[
            VoiceCallTest(call_duration=60.0, call_quality=4.3, call_result="connected"),
            VoiceCallTest(call_duration=55.0, call_quality=3.9, call_result="connected"),
        ],
        events=[RfEvent(event_type="weak_coverage", event_detail="RSRP<-105 @电梯")],
    )


class SampleCommitTest(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.service = SampleResultService(self.db)
        self.query = QueryService(self.db)
        self.project_id = self.create_project("P-RESUME")
        self.point_ids = [self.add_point(self.project_id, "1F", f"点位{i}") for i in range(1, 6)]

    def _count_point_rows(self, point_id: int) -> dict[str, int]:
        return {
            "serving": ServingCellDAO(self.db).count("point_id = ?", (point_id,)),
            "neighbor": NeighborCellDAO(self.db).count("point_id = ?", (point_id,)),
            "performance": PerformanceDAO(self.db).count("point_id = ?", (point_id,)),
            "voice": VoiceCallDAO(self.db).count("point_id = ?", (point_id,)),
            "event": RfEventDAO(self.db).count("point_id = ?", (point_id,)),
        }

    def test_commit_sample_result(self):
        stats = self.service.commit_sample_result(build_result(self.point_ids[0]))
        self.assertEqual(stats["serving_cnt"], 1)
        self.assertEqual(stats["neighbor_cnt"], 2)
        self.assertEqual(stats["perf_cnt"], 1)
        self.assertEqual(stats["call_cnt"], 2)
        self.assertEqual(stats["event_cnt"], 1)
        self.assertEqual(self.point_status(self.point_ids[0]), "done")
        # 首次提交自动把工程推进到 testing
        self.assertEqual(self.project_service.get_project(self.project_id)["status"], "testing")

        detail = self.query.point_detail(self.point_ids[0])
        self.assertEqual(detail["serving_sample_cnt"], 1)
        self.assertEqual(detail["download_speed"], 40.0)
        self.assertEqual(detail["call_cnt"], 2)
        self.assertEqual(detail["call_ok_cnt"], 2)
        self.assertEqual(detail["neighbor"]["same_freq_cnt"], 1)

    def test_recommit_replaces_point_data(self):
        self.service.commit_sample_result(build_result(self.point_ids[0], download=40.0))
        self.service.commit_sample_result(build_result(self.point_ids[0], download=60.0))
        counts = self._count_point_rows(self.point_ids[0])
        self.assertEqual(counts["serving"], 1)
        self.assertEqual(counts["neighbor"], 2)
        self.assertEqual(counts["performance"], 1)
        self.assertEqual(counts["voice"], 2)
        self.assertEqual(counts["event"], 1)
        self.assertEqual(self.query.performance(self.point_ids[0])["download_speed"], 60.0)

    def test_voice_index_continues_without_replace(self):
        point_id = self.point_ids[0]
        self.service.commit_sample_result(build_result(point_id))
        self.service.commit_sample_result(build_result(point_id), replace=False)
        calls = self.query.voice_calls(point_id)
        self.assertEqual([row["call_index"] for row in calls], [1, 2, 3, 4])
        self.assertEqual(ServingCellDAO(self.db).count_by_point(point_id), 2)

    def test_validation_error_keeps_point_pending(self):
        bad = build_result(self.point_ids[0])
        bad.serving = []
        with self.assertRaises(ValueError):
            self.service.commit_sample_result(bad)
        self.assertEqual(self.point_status(self.point_ids[0]), "pending")
        self.assertEqual(sum(self._count_point_rows(self.point_ids[0]).values()), 0)

    def test_unknown_point_raises(self):
        with self.assertRaises(RecordNotFoundError):
            self.service.commit_sample_result(build_result(9999))


class CrashResumeTest(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.service = SampleResultService(self.db)
        self.query = QueryService(self.db)
        self.project_id = self.create_project("P-CRASH")
        self.point_ids = [self.add_point(self.project_id, "1F", f"P{i}") for i in range(1, 6)]

    def _assert_no_rows(self, point_id: int) -> None:
        self.assertEqual(ServingCellDAO(self.db).count("point_id = ?", (point_id,)), 0)
        self.assertEqual(NeighborCellDAO(self.db).count("point_id = ?", (point_id,)), 0)
        self.assertEqual(PerformanceDAO(self.db).count("point_id = ?", (point_id,)), 0)
        self.assertEqual(VoiceCallDAO(self.db).count("point_id = ?", (point_id,)), 0)
        self.assertEqual(RfEventDAO(self.db).count("point_id = ?", (point_id,)), 0)

    def test_crash_mid_commit_rolls_back_and_resumes(self):
        for point_id in self.point_ids[:3]:
            self.service.commit_sample_result(build_result(point_id))
        info = self.query.resume_info(self.project_id)
        self.assertEqual(info["stats"]["done"], 3)
        self.assertEqual(info["next_point"]["point_id"], self.point_ids[3])

        crash_point = self.point_ids[3]
        with mock.patch.object(
            self.service.serving_dao, "insert_many", side_effect=RuntimeError("adb 连接中断")
        ):
            with self.assertRaises(RuntimeError):
                self.service.commit_sample_result(build_result(crash_point))

        self.assertEqual(self.point_status(crash_point), "failed")
        self._assert_no_rows(crash_point)

        # 已落盘的 3 个点位数据不受影响
        self.assertEqual(self.query.resume_info(self.project_id)["stats"]["done"], 3)
        for point_id in self.point_ids[:3]:
            self.assertEqual(self.point_status(point_id), "done")
            self.assertEqual(ServingCellDAO(self.db).count_by_point(point_id), 1)

        # 续测优先回到失败点位
        nxt = self.project_service.resume_point(self.project_id)
        self.assertEqual(nxt["point_id"], crash_point)

        # 重试成功后可继续下一个点位
        stats = self.service.commit_sample_result(build_result(crash_point))
        self.assertEqual(stats["serving_cnt"], 1)
        self.assertEqual(self.point_status(crash_point), "done")
        self.assertEqual(
            self.query.resume_info(self.project_id)["next_point"]["point_id"], self.point_ids[4]
        )

    def test_crash_after_events_insert_rolls_back_all_tables(self):
        point_id = self.point_ids[0]
        with mock.patch.object(
            self.service.event_dao, "insert", side_effect=RuntimeError("写事件失败")
        ):
            with self.assertRaises(RuntimeError):
                self.service.commit_sample_result(build_result(point_id))
        self.assertEqual(self.point_status(point_id), "failed")
        self._assert_no_rows(point_id)
        # 工程状态没有被错误推进
        self.assertEqual(self.project_service.get_project(self.project_id)["status"], "draft")

    def test_reopen_database_keeps_data_and_resumes(self):
        for point_id in self.point_ids[:3]:
            self.service.commit_sample_result(build_result(point_id))
        # 模拟软件崩溃后重启：关闭全部连接，重新打开同一个库文件
        self.db.close_all()
        self.db = DatabaseManager(self.db_path).init()
        query = QueryService(self.db)

        info = query.resume_info(self.project_id)
        self.assertEqual(info["stats"]["done"], 3)
        self.assertEqual(info["stats"]["pending"], 2)
        self.assertEqual(info["next_point"]["point_id"], self.point_ids[3])
        self.assertEqual(ServingCellDAO(self.db).count(), 3)
        self.assertEqual(VoiceCallDAO(self.db).count(), 6)
        integrity, fk_rows = self.db.integrity_check()
        self.assertEqual(integrity, "ok")
        self.assertEqual(fk_rows, [])


class ExportTest(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.service = SampleResultService(self.db)
        self.query = QueryService(self.db)
        self.project_id = self.create_project("P-EXPORT")
        self.point_ids = [self.add_point(self.project_id, "1F", f"E{i}") for i in range(1, 4)]

    def test_export_rows_and_aggregate(self):
        self.service.commit_sample_result(build_result(self.point_ids[0], rsrp=-80.0, download=50.0))
        self.service.commit_sample_result(build_result(self.point_ids[1], rsrp=-90.0, download=30.0))

        rows = self.query.export_rows(self.project_id)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["point_name"], "E1")
        self.assertEqual(rows[0]["download_speed"], 50.0)
        self.assertEqual(rows[2]["test_status"], "pending")

        aggregate = self.query.project_aggregate(self.project_id)
        self.assertEqual(aggregate["points"]["done"], 2)
        self.assertEqual(aggregate["serving"]["record_cnt"], 2)
        self.assertEqual(aggregate["serving"]["rsrp_avg"], -85.0)
        self.assertEqual(aggregate["performance"]["download_avg"], 40.0)
        self.assertEqual(aggregate["events"], {"weak_coverage": 2})

        detail_rows = self.query.export_serving_detail(self.project_id)
        self.assertEqual(len(detail_rows), 2)
        self.assertEqual(detail_rows[0]["mnc"], "00")

        voices = self.query.voice_calls_by_project(self.project_id)
        self.assertEqual(len(voices), 4)
        self.assertEqual(voices[0]["point_name"], "E1")
        self.assertEqual(voices[0]["call_index"], 1)

        performances = self.query.performance_by_project(self.project_id)
        self.assertEqual(len(performances), 2)
        self.assertEqual(performances[0]["point_name"], "E1")
        self.assertEqual(performances[0]["download_speed"], 50.0)


if __name__ == "__main__":
    unittest.main()

