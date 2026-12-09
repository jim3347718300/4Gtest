"""性能测试 / 语音拨测 DAO 测试：1:1 UPSERT、拨测序号唯一、统计与视图。"""

from __future__ import annotations

import unittest

from db.dao.performance_dao import PerformanceDAO
from db.dao.voice_call_dao import VoiceCallDAO
from db.exceptions import DatabaseError, DuplicateRecordError
from db.models import now_text
from tests.db_base import DatabaseTestCase


class PerformanceTest(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.project_id = self.create_project()
        self.point_id = self.add_point(self.project_id, "1F", "大堂")
        self.dao = PerformanceDAO(self.db)

    def test_upsert_keeps_one_row(self):
        self.dao.upsert_by_point(
            {
                "point_id": self.point_id,
                "ping_avg": 30.0,
                "ping_loss": 0.0,
                "upload_speed": 10.0,
                "download_speed": 20.0,
                "test_time": "2026-01-01 10:00:00",
            }
        )
        self.dao.upsert_by_point(
            {
                "point_id": self.point_id,
                "ping_avg": 25.0,
                "ping_loss": 1.0,
                "upload_speed": 12.0,
                "download_speed": 45.0,
                "test_time": "2026-01-01 10:05:00",
            }
        )
        self.assertEqual(self.dao.count(), 1)
        row = self.dao.get_by_point(self.point_id)
        self.assertEqual(row["download_speed"], 45.0)
        self.assertEqual(row["ping_avg"], 25.0)
        self.assertEqual(row["test_time"], "2026-01-01 10:05:00")

    def test_point_id_is_unique(self):
        self.dao.insert({"point_id": self.point_id, "test_time": now_text()})
        with self.assertRaises(DuplicateRecordError):
            self.dao.insert({"point_id": self.point_id, "test_time": now_text()})

    def test_aggregate_project(self):
        self.dao.upsert_by_point(
            {"point_id": self.point_id, "ping_avg": 20.0, "download_speed": 40.0, "test_time": now_text()}
        )
        other = self.add_point(self.project_id, "2F", "楼道")
        self.dao.upsert_by_point(
            {"point_id": other, "ping_avg": 30.0, "download_speed": 60.0, "test_time": now_text()}
        )
        aggregate = self.dao.aggregate_project(self.project_id)
        self.assertEqual(aggregate["tested_point_cnt"], 2)
        self.assertEqual(aggregate["ping_avg"], 25.0)
        self.assertEqual(aggregate["download_avg"], 50.0)
        self.assertEqual(self.dao.count_by_project(self.project_id), 2)

    def test_delete_by_point(self):
        self.dao.insert({"point_id": self.point_id, "test_time": now_text()})
        self.assertEqual(self.dao.delete_by_point(self.point_id), 1)
        self.assertIsNone(self.dao.get_by_point(self.point_id))


class VoiceTest(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.project_id = self.create_project()
        self.point_id = self.add_point(self.project_id, "1F", "大堂")
        self.dao = VoiceCallDAO(self.db)

    def test_upsert_by_call_index(self):
        self.dao.upsert_call(
            {
                "point_id": self.point_id,
                "call_index": 1,
                "call_duration": 60.0,
                "call_quality": 4.0,
                "call_result": "connected",
                "test_time": now_text(),
            }
        )
        self.dao.upsert_call(
            {
                "point_id": self.point_id,
                "call_index": 1,
                "call_duration": 45.0,
                "call_quality": 3.5,
                "call_result": "dropped",
                "test_time": now_text(),
            }
        )
        self.assertEqual(self.dao.count(), 1)
        row = self.dao.get_by_index(self.point_id, 1)
        self.assertEqual(row["call_quality"], 3.5)
        self.assertEqual(row["call_result"], "dropped")

    def test_duplicate_call_index_rejected(self):
        self.dao.insert({"point_id": self.point_id, "call_index": 1, "test_time": now_text()})
        with self.assertRaises(DuplicateRecordError):
            self.dao.insert({"point_id": self.point_id, "call_index": 1, "test_time": now_text()})

    def test_stats_and_max_index(self):
        for index, (quality, result) in enumerate(
            [(4.2, "connected"), (3.8, "connected"), (4.6, "no_answer")], start=1
        ):
            self.dao.upsert_call(
                {
                    "point_id": self.point_id,
                    "call_index": index,
                    "call_duration": 30.0,
                    "call_quality": quality,
                    "call_result": result,
                    "test_time": now_text(),
                }
            )
        stats = self.dao.stats(self.point_id)
        self.assertEqual(stats["call_cnt"], 3)
        self.assertEqual(stats["connected_cnt"], 2)
        self.assertEqual(stats["dropped_cnt"], 0)
        self.assertEqual(stats["avg_mos"], 4.2)
        self.assertEqual(stats["total_duration"], 90.0)
        self.assertEqual(self.dao.max_call_index(self.point_id), 3)
        self.assertEqual(self.dao.avg_quality(self.point_id), 4.2)
        self.assertEqual(
            [row["call_index"] for row in self.dao.list_by_point(self.point_id)], [1, 2, 3]
        )

    def test_mos_and_result_check(self):
        with self.assertRaises(DatabaseError):
            self.dao.insert(
                {
                    "point_id": self.point_id,
                    "call_index": 1,
                    "call_quality": 6.0,
                    "test_time": now_text(),
                }
            )
        with self.assertRaises(DatabaseError):
            self.dao.insert(
                {
                    "point_id": self.point_id,
                    "call_index": 2,
                    "call_result": "unknown",
                    "test_time": now_text(),
                }
            )

    def test_v_point_full_joins_performance_and_voice(self):
        PerformanceDAO(self.db).upsert_by_point(
            {
                "point_id": self.point_id,
                "download_speed": 55.0,
                "ping_avg": 18.0,
                "test_time": now_text(),
            }
        )
        self.dao.upsert_call(
            {
                "point_id": self.point_id,
                "call_index": 1,
                "call_quality": 4.5,
                "call_result": "connected",
                "test_time": now_text(),
            }
        )
        row = self.db.query_one("SELECT * FROM v_point_full WHERE point_id = ?", (self.point_id,))
        self.assertEqual(row["download_speed"], 55.0)
        self.assertEqual(row["ping_avg"], 18.0)
        self.assertEqual(row["call_cnt"], 1)
        self.assertEqual(row["call_ok_cnt"], 1)
        self.assertEqual(row["avg_call_quality"], 4.5)


if __name__ == "__main__":
    unittest.main()

