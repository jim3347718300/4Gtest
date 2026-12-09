"""语音通话拨测表 t_voice_call_test 的 DAO（UNIQUE(point_id, call_index) + UPSERT）。"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping

from db.dao.base_dao import BaseDAO
from db.models import VoiceCallTest

_UPDATE_COLUMNS = ("call_duration", "call_quality", "call_result", "test_time")


class VoiceCallDAO(BaseDAO):
    table = "t_voice_call_test"
    pk = "call_id"
    columns = (
        "call_id",
        "point_id",
        "call_index",
        "call_duration",
        "call_quality",
        "call_result",
        "test_time",
    )
    model_cls = VoiceCallTest

    def upsert_call(self, data: Mapping[str, Any]) -> int:
        """同一采样点同一拨测序号覆盖写入。"""
        return self.upsert(
            data,
            conflict_columns=("point_id", "call_index"),
            update_columns=_UPDATE_COLUMNS,
        )

    def bulk_upsert(self, records: list[Mapping[str, Any]]) -> int:
        affected = 0
        for record in records:
            affected += self.upsert_call(record)
        return affected

    def list_by_point(self, point_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_voice_call_test WHERE point_id = ? ORDER BY call_index",
            (point_id,),
        )

    def get_by_index(self, point_id: int, call_index: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_voice_call_test WHERE point_id = ? AND call_index = ?",
            (point_id, call_index),
        )

    def max_call_index(self, point_id: int) -> int:
        value = self.max_value("call_index", "point_id = ?", (point_id,))
        return int(value or 0)

    def stats(self, point_id: int) -> dict[str, Any]:
        row = self.db.query_one(
            """
            SELECT COUNT(*)                                                          AS call_cnt,
                   COALESCE(SUM(CASE WHEN call_result = 'connected' THEN 1 ELSE 0 END), 0) AS connected_cnt,
                   COALESCE(SUM(CASE WHEN call_result = 'dropped'   THEN 1 ELSE 0 END), 0) AS dropped_cnt,
                   ROUND(AVG(call_quality), 2)                                       AS avg_mos,
                   ROUND(SUM(call_duration), 1)                                      AS total_duration
              FROM t_voice_call_test
             WHERE point_id = ?
            """,
            (point_id,),
        )
        return dict(row) if row is not None else {}

    def avg_quality(self, point_id: int) -> float | None:
        value = self.db.query_scalar(
            "SELECT AVG(call_quality) FROM t_voice_call_test WHERE point_id = ?", (point_id,)
        )
        return None if value is None else round(float(value), 2)

    def count_by_point(self, point_id: int) -> int:
        return self.count("point_id = ?", (point_id,))

    def delete_by_point(self, point_id: int) -> int:
        return self.delete_where("point_id = ?", (point_id,))
