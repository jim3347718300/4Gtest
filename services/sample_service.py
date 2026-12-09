"""采样点业务层：一个采样点的全部数据 = 一个事务。

提交顺序（同一事务内）：
    清理旧数据 -> 服务小区 -> 邻区 -> GNSS 定位/卫星 -> 性能 -> 拨测 -> 事件
    -> 点位置 done -> 工程刷新
任一步失败整体回滚，随后在事务之外把点位标记为 failed 并抛出异常，
保证"要么整点成功、要么整点无脏数据"，是断点续测的基础。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Sequence

from db.database import DatabaseManager
from db.dao.gnss_dao import GnssSampleDAO, GnssSatelliteDAO
from db.dao.neighbor_cell_dao import NeighborCellDAO
from db.dao.performance_dao import PerformanceDAO
from db.dao.project_dao import ProjectDAO
from db.dao.rf_event_dao import RfEventDAO
from db.dao.sample_point_dao import SamplePointDAO
from db.dao.serving_cell_dao import ServingCellDAO
from db.dao.voice_call_dao import VoiceCallDAO
from db.exceptions import RecordNotFoundError
from db.models import (
    CALL_RESULT,
    EVENT_TYPE,
    GNSS_CONSTELLATION,
    NETWORK_MODE,
    GnssSample,
    GnssSatellite,
    NeighborCell,
    PerformanceTest,
    RfEvent,
    ServingCell,
    VoiceCallTest,
    check_flag,
    check_mos,
    check_pci,
    ensure_member,
    now_text,
)

logger = logging.getLogger(__name__)


@dataclass
class SampleResult:
    """单个采样点的一次完整采集结果。"""

    point_id: int
    sample_time: str | None = None
    serving: list[ServingCell] = field(default_factory=list)
    neighbors: list[NeighborCell] = field(default_factory=list)
    performance: PerformanceTest | None = None
    voice_calls: list[VoiceCallTest] = field(default_factory=list)
    events: list[RfEvent] = field(default_factory=list)
    gnss: GnssSample | None = None
    satellites: list[GnssSatellite] = field(default_factory=list)


class SampleResultService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.point_dao = SamplePointDAO(db)
        self.project_dao = ProjectDAO(db)
        self.serving_dao = ServingCellDAO(db)
        self.neighbor_dao = NeighborCellDAO(db)
        self.gnss_dao = GnssSampleDAO(db)
        self.satellite_dao = GnssSatelliteDAO(db)
        self.performance_dao = PerformanceDAO(db)
        self.voice_dao = VoiceCallDAO(db)
        self.event_dao = RfEventDAO(db)

    # ------------------------------------------------------------------
    # 单点提交
    # ------------------------------------------------------------------
    def commit_sample_result(
        self,
        result: SampleResult,
        *,
        replace: bool = True,
        mark_done: bool = True,
    ) -> dict[str, int]:
        """提交单个采样点结果（单点原子事务）。

        replace=True 时覆盖该点历史射频/性能/拨测数据。
        mark_done=False 用于自动化测试的分步提交：射频数据先落库，点位保持
        「测试中」，等 Ping / 速率 / 拨测全部完成后再由执行引擎标记 done。
        """
        point = self.point_dao.get(result.point_id)
        if point is None:
            raise RecordNotFoundError(f"采样点不存在：point_id={result.point_id}")
        project_id = int(point["project_id"])
        self._validate(result)
        sample_time = result.sample_time or now_text()

        try:
            with self.db.transaction():
                if replace:
                    self.serving_dao.delete_by_point(result.point_id)
                    self.neighbor_dao.delete_by_point(result.point_id)
                    self.performance_dao.delete_by_point(result.point_id)
                    self.voice_dao.delete_by_point(result.point_id)
                    self.event_dao.delete_by_point(result.point_id)

                serving_cnt = self.serving_dao.insert_many(self._serving_rows(result, sample_time))
                neighbor_cnt = self.neighbor_dao.insert_many(self._neighbor_rows(result, sample_time))
                gnss_cnt, satellite_cnt = self._save_gnss(result)
                perf_cnt = self._save_performance(result, sample_time)
                call_cnt = self._save_calls(result, sample_time, replace)
                event_cnt = self._save_events(result, project_id, sample_time)

                if mark_done:
                    self.point_dao.mark_done(result.point_id)
                else:
                    self.point_dao.update_status(result.point_id, "testing")
                fields: dict[str, Any] = {"update_time": now_text()}
                project = self.project_dao.get(project_id)
                if project is not None and project["status"] == "draft":
                    fields["status"] = "testing"
                self.project_dao.update(project_id, **fields)
        except Exception:
            logger.exception("采样点数据提交失败，已回滚：point_id=%s", result.point_id)
            self._mark_failed(result.point_id)
            raise

        return {
            "point_id": result.point_id,
            "serving_cnt": serving_cnt,
            "neighbor_cnt": neighbor_cnt,
            "gnss_cnt": gnss_cnt,
            "satellite_cnt": satellite_cnt,
            "perf_cnt": perf_cnt,
            "call_cnt": call_cnt,
            "event_cnt": event_cnt,
        }

    # ------------------------------------------------------------------
    # 行数据构造
    # ------------------------------------------------------------------
    @staticmethod
    def _serving_rows(result: SampleResult, sample_time: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for cell in result.serving:
            data = cell.to_params()
            data.pop("record_id", None)
            data["point_id"] = result.point_id
            data["sample_time"] = cell.sample_time or sample_time
            data["network_mode"] = cell.network_mode or "LTE"
            data["sample_count"] = cell.sample_count or 1
            rows.append(data)
        return rows

    @staticmethod
    def _neighbor_rows(result: SampleResult, sample_time: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for neighbor in result.neighbors:
            data = neighbor.to_params()
            data.pop("neighbor_id", None)
            data["point_id"] = result.point_id
            data["sample_time"] = neighbor.sample_time or sample_time
            data["is_same_freq"] = (
                1 if neighbor.is_same_freq is None else check_flag(neighbor.is_same_freq, "is_same_freq")
            )
            data["is_handover_candidate"] = (
                0
                if neighbor.is_handover_candidate is None
                else check_flag(neighbor.is_handover_candidate, "is_handover_candidate")
            )
            rows.append(data)
        return rows

    def _save_gnss(self, result: SampleResult) -> tuple[int, int]:
        """定位/卫星是点位级快照：每次提交都覆盖旧记录，避免重复累加。

        没有定位时也要删掉旧行：否则复测到室内（拿不到 GPS）后，
        界面还会显示上一次室外的经纬度。
        """
        self.gnss_dao.delete_by_point(result.point_id)
        if result.gnss is None:
            return 0, 0
        data = result.gnss.to_params()
        data.pop("gnss_id", None)
        data["point_id"] = result.point_id
        gnss_id = self.gnss_dao.insert(data)
        rows: list[dict[str, Any]] = []
        for satellite in result.satellites:
            params = satellite.to_params()
            params.pop("sat_id", None)
            params["gnss_id"] = gnss_id
            rows.append(params)
        return 1, self.satellite_dao.insert_many(rows)

    def _save_performance(self, result: SampleResult, sample_time: str) -> int:
        if result.performance is None:
            return 0
        data = result.performance.to_params()
        data.pop("perf_id", None)
        data["point_id"] = result.point_id
        data["test_time"] = result.performance.test_time or sample_time
        return self.performance_dao.upsert_by_point(data)

    def _save_calls(self, result: SampleResult, sample_time: str, replace: bool) -> int:
        if not result.voice_calls:
            return 0
        next_index = 1 if replace else self.voice_dao.max_call_index(result.point_id) + 1
        affected = 0
        for call in result.voice_calls:
            data = call.to_params()
            data.pop("call_id", None)
            data["point_id"] = result.point_id
            data["test_time"] = call.test_time or sample_time
            if call.call_index is None:
                data["call_index"] = next_index
                next_index += 1
            affected += self.voice_dao.upsert_call(data)
        return affected

    def _save_events(self, result: SampleResult, project_id: int, sample_time: str) -> int:
        affected = 0
        for event in result.events:
            data = event.to_params()
            data.pop("event_id", None)
            data["project_id"] = project_id
            data["point_id"] = result.point_id
            data["event_time"] = event.event_time or sample_time
            affected += self.event_dao.insert(data)
        return affected

    # ------------------------------------------------------------------
    # 校验 / 失败兜底
    # ------------------------------------------------------------------
    def _validate(self, result: SampleResult) -> None:
        if not result.serving:
            raise ValueError("采样点结果必须包含至少一条服务小区数据")
        for cell in result.serving:
            ensure_member(NETWORK_MODE, cell.network_mode or "LTE", "network_mode")
            check_pci(cell.pci)
            if cell.bler is not None and not 0 <= float(cell.bler) <= 1:
                raise ValueError(f"bler 必须是 0~1 的比例：{cell.bler}")
        for neighbor in result.neighbors:
            check_pci(neighbor.pci)
            if neighbor.is_same_freq is not None:
                check_flag(neighbor.is_same_freq, "is_same_freq")
            if neighbor.is_handover_candidate is not None:
                check_flag(neighbor.is_handover_candidate, "is_handover_candidate")
        for call in result.voice_calls:
            if call.call_quality is not None:
                check_mos(call.call_quality)
            ensure_member(CALL_RESULT, call.call_result, "call_result", allow_none=True)
            if call.call_index is not None and int(call.call_index) < 1:
                raise ValueError(f"call_index 必须 >= 1：{call.call_index}")
        for event in result.events:
            ensure_member(EVENT_TYPE, event.event_type, "event_type")
        if result.gnss is not None:
            row = result.gnss
            if row.latitude is not None and not -90 <= float(row.latitude) <= 90:
                raise ValueError(f"latitude 必须在 -90~90 之间：{row.latitude}")
            if row.longitude is not None and not -180 <= float(row.longitude) <= 180:
                raise ValueError(f"longitude 必须在 -180~180 之间：{row.longitude}")
            if row.used_in_fix is not None and int(row.used_in_fix) < 0:
                raise ValueError(f"used_in_fix 不能为负数：{row.used_in_fix}")
        for satellite in result.satellites:
            ensure_member(
                GNSS_CONSTELLATION,
                satellite.constellation or "unknown",
                "constellation",
            )
            check_flag(satellite.used_in_fix, "used_in_fix")

    def _mark_failed(self, point_id: int) -> None:
        """事务外单独提交失败状态（即使原事务回滚，也要留下续测线索）。"""
        try:
            with self.db.transaction():
                self.point_dao.mark_failed(point_id)
        except Exception:  # pragma: no cover - 数据库已不可用时只能记录日志
            logger.exception("标记采样点失败状态时出错：point_id=%s", point_id)

    # ------------------------------------------------------------------
    # 其它写入入口
    # ------------------------------------------------------------------
    def record_events(self, project_id: int, events: Sequence[RfEvent]) -> int:
        """记录与具体采样点无关的射频事件（如路测切换失败）。"""
        if self.project_dao.get(project_id) is None:
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")
        if not events:
            return 0
        rows: list[dict[str, Any]] = []
        for event in events:
            ensure_member(EVENT_TYPE, event.event_type, "event_type")
            data = event.to_params()
            data.pop("event_id", None)
            data["project_id"] = project_id
            data["event_time"] = event.event_time or now_text()
            if data.get("point_id") is None:
                data.pop("point_id", None)
            rows.append(data)
        with self.db.transaction():
            return self.event_dao.insert_many(rows)


