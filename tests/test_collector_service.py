"""CollectService 端到端测试：假 adb -> 采样 -> 聚合 -> 单事务提交 -> 查询。"""

from __future__ import annotations

import unittest

from collector.adb_client import AdbClient
from collector.collect_service import CollectService
from collector.config import CollectorConfig
from collector.errors import CollectorError
from services.query_service import QueryService
from tests.collector_fixtures import FakeRunner, load_fixture
from tests.db_base import DatabaseTestCase

VIVO_REGISTRY = load_fixture("registry_vivo_v2309a.txt")
VIVO_PROPS = load_fixture("getprop_vivo_v2309a.txt")
OPEN_REGISTRY = load_fixture("registry_lte_open.txt")


class CollectServiceTest(DatabaseTestCase):
    def make_service(self, runner: FakeRunner) -> CollectService:
        config = CollectorConfig(interval_ms=50, sample_count=3, retry=0)
        client = AdbClient("adb", runner=runner, retry=0, shell_timeout_s=5.0)
        return CollectService(self.db, config, client=client)

    def test_collect_point_commits(self) -> None:
        runner = FakeRunner(registry_text=VIVO_REGISTRY, props_text=VIVO_PROPS)
        project_id = self.create_project()
        point_id = self.add_point(project_id, "1F", "lobby")
        service = self.make_service(runner)
        progress = []
        outcome = service.collect_point(point_id, count=3, interval_ms=50, on_progress=progress.append)

        self.assertEqual(outcome.point_id, point_id)
        self.assertEqual(outcome.project_id, project_id)
        self.assertEqual(outcome.valid_samples, 3)
        self.assertEqual(outcome.failed_samples, 0)
        self.assertEqual(outcome.serving_rows, 1)
        self.assertEqual(outcome.neighbor_rows, 0)
        self.assertEqual(outcome.commit["serving_cnt"], 1)
        self.assertIn("pci", outcome.missing)
        self.assertGreaterEqual(len(progress), 3)
        self.assertEqual(progress[-1].band, "B40")

        self.assertEqual(self.point_status(point_id), "done")
        detail = QueryService(self.db).point_detail(point_id)
        self.assertEqual(detail["test_status"], "done")
        self.assertEqual(detail["rsrp_avg"], -91.0)
        self.assertEqual(detail["sinr_avg"], 24.0)

        rows = QueryService(self.db).serving_records(point_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sample_count"], 3)
        self.assertEqual(rows[0]["band"], "B40")
        self.assertEqual(rows[0]["earfcn_dl"], 39148)
        self.assertIsNone(rows[0]["pci"])
        self.assertIsNone(rows[0]["ci"])
        self.assertIn("pci", rows[0]["raw_json"])

    def test_collect_failure_marks_point_failed(self) -> None:
        runner = FakeRunner(registry_error="error: device offline")
        project_id = self.create_project(project_no="P-002")
        point_id = self.add_point(project_id, "B1", "garage")
        service = self.make_service(runner)
        with self.assertRaises(CollectorError):
            service.collect_point(point_id, count=3, interval_ms=50)
        self.assertEqual(self.point_status(point_id), "failed")

    def test_open_registry_fills_identity_and_neighbors(self) -> None:
        runner = FakeRunner(registry_text=OPEN_REGISTRY, props_text=VIVO_PROPS)
        project_id = self.create_project(project_no="P-003")
        point_id = self.add_point(project_id, "2F", "office")
        service = self.make_service(runner)
        outcome = service.collect_point(point_id, count=2, interval_ms=50)
        self.assertEqual(outcome.valid_samples, 2)
        self.assertEqual(outcome.neighbor_rows, 1)
        self.assertNotIn("pci", outcome.missing)

        row = QueryService(self.db).serving_records(point_id)[0]
        self.assertEqual(row["pci"], 42)
        self.assertEqual(row["ci"], 139814401)
        self.assertEqual(row["enb_id"], 139814401 >> 8)
        self.assertEqual(row["earfcn_dl"], 1300)
        self.assertEqual(row["earfcn_ul"], 19300)
        neighbors = QueryService(self.db).neighbor_records(point_id)
        self.assertEqual(len(neighbors), 1)
        self.assertEqual(neighbors[0]["pci"], 43)
        self.assertEqual(neighbors[0]["is_handover_candidate"], 1)

    def test_sample_callback_receives_each_valid_snapshot(self) -> None:
        """schema v5 轨迹钩子：真实采集链路每个有效样本回调一次。"""
        runner = FakeRunner(registry_text=OPEN_REGISTRY, props_text=VIVO_PROPS)
        project_id = self.create_project(project_no="P-CALLBACK")
        point_id = self.add_point(project_id, "1F", "trace")
        service = self.make_service(runner)
        captured: list[tuple[object, list[object]]] = []
        outcome = service.collect_point(
            point_id,
            count=2,
            interval_ms=50,
            sample_callback=lambda sample, events: captured.append((sample, list(events))),
        )
        self.assertEqual(outcome.valid_samples, 2)
        self.assertEqual(len(captured), 2)
        first, events = captured[0]
        self.assertTrue(first.valid)
        self.assertEqual(first.pci, 42)
        self.assertEqual(first.ci, 139814401)
        self.assertEqual(first.earfcn, 1300)
        self.assertEqual(first.band, "B3")
        self.assertEqual(len(first.neighbors), 1)
        self.assertEqual(first.neighbors[0].pci, 43)
        self.assertIsInstance(events, list)

    def test_collect_next_resumes_remaining_point(self) -> None:
        runner = FakeRunner(registry_text=VIVO_REGISTRY, props_text=VIVO_PROPS)
        project_id = self.create_project(project_no="P-004")
        first = self.add_point(project_id, "1F", "a")
        second = self.add_point(project_id, "1F", "b")
        service = self.make_service(runner)
        service.collect_point(first, count=1, interval_ms=50)
        outcome = service.collect_next(project_id, count=1, interval_ms=50)
        self.assertIsNotNone(outcome)
        assert outcome is not None
        self.assertEqual(outcome.point_id, second)
        self.assertIsNone(service.collect_next(project_id, count=1, interval_ms=50))  # 没有剩余点

    def test_continuous_returns_metrics(self) -> None:
        runner = FakeRunner(registry_text=VIVO_REGISTRY, props_text=VIVO_PROPS)
        service = self.make_service(runner)
        metrics = service.continuous(count=2, interval_ms=50, sleep=False)
        self.assertEqual(len(metrics), 2)
        self.assertEqual(metrics[0].rsrp, -91.0)
        self.assertEqual(metrics[0].band, "B40")

    def test_capabilities_vivo(self) -> None:
        runner = FakeRunner(registry_text=VIVO_REGISTRY, props_text=VIVO_PROPS)
        service = self.make_service(runner)
        caps = service.capabilities()
        self.assertEqual(caps["vendor"], "vivo")
        self.assertFalse(caps["identity_expected"])
        self.assertIn("pci", caps["missing_hint"])


if __name__ == "__main__":
    unittest.main()
