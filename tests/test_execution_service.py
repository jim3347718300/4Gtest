"""自动化执行引擎测试：分步落库、断点续测、批量跳过。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from collector.network_probe import PingResult, SpeedResult
from collector.voice_call import VoiceCallOutcome
from db.dao.performance_dao import PerformanceDAO
from db.dao.serving_cell_dao import ServingCellDAO
from db.dao.voice_call_dao import VoiceCallDAO
from db.models import NeighborCell, ServingCell
from services.sample_service import SampleResult, SampleResultService
from services.test_execution_service import (
    STAGE_PING,
    STAGE_RF,
    STAGE_SPEED,
    STAGE_VOICE,
    RunControl,
    TestExecutionService,
    TestOptions,
)
from tests.db_base import DatabaseTestCase


class FakeCollector:
    """替身射频采集：只写一条服务小区 + 一条邻区，并记录调用。"""

    def __init__(self, db) -> None:
        self.service = SampleResultService(db)
        self.calls: list[dict] = []

    def collect_point(self, point_id: int, **kwargs):
        self.calls.append({"point_id": point_id, **kwargs})
        result = SampleResult(
            point_id=point_id,
            serving=[
                ServingCell(
                    pci=42,
                    mcc=460,
                    mnc="01",
                    ci=139814401,
                    enb_id=546150,
                    tac=5941,
                    earfcn_dl=1300,
                    band="B3",
                    bandwidth=15.0,
                    rsrp=-95.0,
                    rsrq=-10.0,
                    sinr=12.0,
                    sample_count=kwargs.get("count") or 1,
                )
            ],
            neighbors=[NeighborCell(pci=43, earfcn=1300, rsrp=-105.0, is_same_freq=1)],
        )
        self.service.commit_sample_result(
            result,
            replace=bool(kwargs.get("replace", True)),
            mark_done=False,
        )
        callback = kwargs.get("on_progress")
        if callback is not None:
            callback(
                SimpleNamespace(
                    index=1,
                    total=kwargs.get("count") or 1,
                    message="",
                    rsrp=-95.0,
                    sinr=12.0,
                    pci=42,
                    band="B3",
                    earfcn=1300,
                )
            )
        return SimpleNamespace(
            serving_rows=1,
            neighbor_rows=1,
            event_count=0,
            valid_samples=1,
            requested_samples=kwargs.get("count") or 1,
        )


class FakeProbe:
    def __init__(self) -> None:
        self.ping_calls = 0
        self.download_calls = 0
        self.upload_calls = 0
        self.ping_fails = False

    def ping(self, host=None, count=None, **_kwargs) -> PingResult:
        self.ping_calls += 1
        if self.ping_fails:
            return PingResult(host=str(host), error="模拟 Ping 失败")
        return PingResult(
            host=str(host or ""),
            sent=4,
            received=4,
            loss_percent=0.0,
            avg_ms=25.0,
            min_ms=20.0,
            max_ms=30.0,
        )

    def download(self, *_args, **_kwargs) -> SpeedResult:
        self.download_calls += 1
        return SpeedResult(
            direction="download", mbps=42.0, bytes_transferred=1000, seconds=1.0, source="adb-curl"
        )

    def upload(self, *_args, **_kwargs) -> SpeedResult:
        self.upload_calls += 1
        return SpeedResult(
            direction="upload", mbps=8.0, bytes_transferred=500, seconds=1.0, source="adb-curl"
        )


class FakeDialer:
    def __init__(self) -> None:
        self.calls: list[int] = []

    def run_call(self, index: int, number: str, **_kwargs) -> VoiceCallOutcome:
        self.calls.append(index)
        if index == 4:
            return VoiceCallOutcome(
                index=index, number=number, dialed=True, connected=True, duration_s=8.0, result="dropped"
            )
        if index == 5:
            return VoiceCallOutcome(
                index=index, number=number, dialed=True, connected=False, duration_s=0.0, result="no_answer"
            )
        return VoiceCallOutcome(
            index=index, number=number, dialed=True, connected=True, duration_s=30.0, result="connected"
        )


def quality_provider(index: int, _call: VoiceCallOutcome) -> str:
    return {1: "clear", 2: "intermittent", 3: "noisy", 4: "dropped", 5: "no_answer"}[index]


class ExecutionServiceTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.create_project("P-AUTO")
        self.point_ids = [self.add_point(self.project_id, "1F", f"点位{i}") for i in range(1, 4)]
        self.collector = FakeCollector(self.db)
        self.probe = FakeProbe()
        self.dialer = FakeDialer()
        self.service = TestExecutionService(
            self.db,
            collect_service=self.collector,
            network_probe=self.probe,
            voice_dialer=self.dialer,
        )

    def _run(self, point_id: int, *, resume: bool = True):
        return self.service.run_point(
            point_id,
            options=TestOptions(resume=resume, point_interval_s=0.0),
            quality_provider=quality_provider,
        )

    def test_single_point_writes_each_step_and_finishes(self) -> None:
        progress = []
        outcome = self.service.run_point(
            self.point_ids[0],
            options=TestOptions(resume=True),
            on_progress=progress.append,
            quality_provider=quality_provider,
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(self.point_status(self.point_ids[0]), "done")
        self.assertEqual(len(self.collector.calls), 1)
        self.assertFalse(self.collector.calls[0]["mark_done"])

        perf = PerformanceDAO(self.db).get_by_point(self.point_ids[0])
        self.assertEqual(perf["ping_avg"], 25.0)
        self.assertEqual(perf["ping_loss"], 0.0)
        self.assertEqual(perf["download_speed"], 42.0)
        self.assertEqual(perf["upload_speed"], 8.0)

        calls = VoiceCallDAO(self.db).list_by_point(self.point_ids[0])
        self.assertEqual([row["call_index"] for row in calls], [1, 2, 3, 4, 5])
        self.assertEqual([row["call_quality"] for row in calls], [5.0, 3.0, 2.0, 1.0, 1.0])
        self.assertEqual(
            [row["call_result"] for row in calls],
            ["connected", "connected", "connected", "dropped", "no_answer"],
        )
        stages = {item.stage for item in progress}
        self.assertTrue({STAGE_RF, STAGE_PING, STAGE_SPEED, STAGE_VOICE}.issubset(stages))
        state = self.service.inspect(self.point_ids[0])
        self.assertTrue(state.is_complete(5))
        self.assertEqual(self.service.progress_text(state, 5), "射频✓ · Ping✓ · 速率✓ · 拨测5/5")

    def test_resume_skips_rf_ping_and_existing_calls(self) -> None:
        self._run(self.point_ids[0])
        self.db.execute(
            "UPDATE t_performance_test SET download_speed = NULL WHERE point_id = ?",
            (self.point_ids[0],),
        )
        VoiceCallDAO(self.db).delete_where("point_id = ? AND call_index = ?", (self.point_ids[0], 3))
        self.assertEqual(len(self.collector.calls), 1)
        ping_before = self.probe.ping_calls
        download_before = self.probe.download_calls
        self.dialer.calls.clear()

        outcome = self._run(self.point_ids[0])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(self.collector.calls), 1)  # 不重复射频采集
        self.assertEqual(self.probe.ping_calls, ping_before)  # 不重复 Ping
        self.assertEqual(self.probe.download_calls, download_before + 1)
        self.assertEqual(self.dialer.calls, [3])  # 只补第 3 次
        self.assertEqual(VoiceCallDAO(self.db).count_by_point(self.point_ids[0]), 5)
        self.assertEqual(
            PerformanceDAO(self.db).get_by_point(self.point_ids[0])["download_speed"], 42.0
        )

    def test_ping_failure_keeps_rf_and_resume_completes(self) -> None:
        self.probe.ping_fails = True
        outcome = self._run(self.point_ids[0])
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(self.point_status(self.point_ids[0]), "failed")
        self.assertEqual(ServingCellDAO(self.db).count_by_point(self.point_ids[0]), 1)
        self.assertIsNone(PerformanceDAO(self.db).get_by_point(self.point_ids[0]))

        self.probe.ping_fails = False
        outcome = self._run(self.point_ids[0])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(self.collector.calls), 1)  # 复用第一次的射频数据
        self.assertEqual(self.point_status(self.point_ids[0]), "done")

    def test_batch_skip_current_point(self) -> None:
        control = RunControl()
        control.request_skip()
        outcomes = self.service.run_points(
            self.project_id,
            options=TestOptions(resume=True, point_interval_s=0.0),
            control=control,
            quality_provider=quality_provider,
        )
        self.assertEqual(len(outcomes), 3)
        self.assertEqual(outcomes[0].status, "skipped")
        self.assertEqual(self.point_status(self.point_ids[0]), "skipped")
        self.assertEqual(
            [self.point_status(point_id) for point_id in self.point_ids[1:]], ["done", "done"]
        )
        self.assertEqual(len(self.collector.calls), 2)

    def test_progress_map_reports_all_points(self) -> None:
        self._run(self.point_ids[0])
        states = self.service.progress_map(self.project_id)
        self.assertEqual(set(states), set(self.point_ids))
        self.assertTrue(states[self.point_ids[0]].is_complete(5))
        self.assertFalse(states[self.point_ids[1]].has_rf)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

