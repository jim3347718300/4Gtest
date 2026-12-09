"""测试会话与逐样本轨迹采集服务（schema v5）。

职责边界：
    * 会话状态机：running -> paused -> running -> finished / aborted；
    * 把每个采样快照（射频、服务小区标识、GNSS、邻区、事件）写成一行轨迹；
    * 轨迹采集复用 ``CollectService``，只通过逐样本回调取数，不复制采样逻辑。

页面只调用本服务，不出现 SQL；轨迹写入失败会向上抛出，避免“采集成功但轨迹静默丢失”。

English concurrency note:
    * A session has at most one writer at a time; ``_ACTIVE_STATUSES`` is the
      source of truth for pause/resume/finish transitions.
    * Trace rows are appended from the collector callback thread. The DAO uses
      short transactions, and any write failure is propagated so callers never
      report a successful test with silently missing samples.
"""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, Any, Callable, Sequence

from collector.merge import SampleMetrics
from db.dao.sample_point_dao import SamplePointDAO
from db.dao.sample_trace_dao import SampleTraceDAO
from db.dao.test_session_dao import TestSessionDAO
from db.database import DatabaseManager
from db.exceptions import RecordNotFoundError
from db.models import (
    SESSION_TRANSPORT,
    TIME_FORMAT,
    TRACE_SOURCE,
    RfEvent,
    ensure_member,
    now_text,
)
from services.project_service import ProjectService

if TYPE_CHECKING:  # 避免 collector -> services 包初始化时的循环导入
    from collector.collect_service import CollectOutcome, CollectService

ProgressCallback = Callable[[Any], None]

# English: terminal states are intentionally separate from active states so a
# finished session can never be resumed by a late callback.
_ACTIVE_STATUSES = frozenset({"running", "paused"})
_END_STATUSES = frozenset({"finished", "aborted"})


class TraceCollectionService:
    """会话生命周期 + 逐样本轨迹落库 + 轨迹采集入口。"""

    def __init__(
        self,
        db: DatabaseManager,
        *,
        collect_service: "CollectService | None" = None,
    ) -> None:
        self.db = db
        self.collect_service = collect_service
        self.project_service = ProjectService(db)
        self.session_dao = TestSessionDAO(db)
        self.trace_dao = SampleTraceDAO(db)
        self.point_dao = SamplePointDAO(db)

    # ------------------------------------------------------------------
    # 会话查询
    # ------------------------------------------------------------------
    def list_sessions(self, project_id: int, status: str | None = None) -> list[Any]:
        return self.session_dao.list_by_project(int(project_id), status)

    def session_summaries(self, project_id: int) -> list[Any]:
        """会话 + 轨迹统计（v_trace_session_summary），列表页直接展示。"""
        return self.db.query_all(
            "SELECT * FROM v_trace_session_summary WHERE project_id = ? "
            "ORDER BY start_time DESC, session_id DESC",
            (int(project_id),),
        )

    def get_session(self, session_id: int) -> Any | None:
        return self.session_dao.get(int(session_id))

    def require_session(self, session_id: int) -> Any:
        row = self.session_dao.get(int(session_id))
        if row is None:
            raise RecordNotFoundError(f"测试会话不存在：session_id={session_id}")
        return row

    def running_session(self, project_id: int) -> Any | None:
        return self.session_dao.latest_running(int(project_id))

    def session_summary(self, session_id: int) -> Any | None:
        return self.session_dao.summary(int(session_id))

    # ------------------------------------------------------------------
    # 会话状态机
    # ------------------------------------------------------------------
    def start_session(
        self,
        project_id: int,
        session_name: str = "",
        *,
        transport: str = "adb",
        remark: str | None = None,
        reuse_running: bool = False,
    ) -> int:
        """新建会话并置为 running。

        ``reuse_running=True`` 时如果工程已有进行中的会话，直接返回它；
        默认拒绝重复创建，避免同一次测试的数据被拆到两个会话里。
        """
        project = self.project_service.require_project(int(project_id))
        transport_code = ensure_member(SESSION_TRANSPORT, transport, "transport")
        running = self.session_dao.latest_running(int(project["project_id"]))
        if running is not None:
            if reuse_running:
                return int(running["session_id"])
            raise ValueError(
                f"工程 {project['project_no']} 已有进行中的会话"
                f"（session_id={running['session_id']}），请先结束或继续该会话"
            )
        name = str(session_name or "").strip() or f"轨迹会话 {now_text()}"
        with self.db.transaction():
            return self.session_dao.create(
                int(project["project_id"]),
                name,
                now_text(),
                status="running",
                transport=transport_code,
                remark=(str(remark).strip() if remark else None),
            )

    def ensure_session(
        self,
        project_id: int,
        session_name: str = "",
        *,
        transport: str = "adb",
        remark: str | None = None,
    ) -> int:
        """取当前运行会话；没有则新建（页面“继续采集”入口）。"""
        return self.start_session(
            project_id,
            session_name,
            transport=transport,
            remark=remark,
            reuse_running=True,
        )

    def pause_session(self, session_id: int) -> int:
        return self._transition(session_id, {"running"}, "paused")

    def resume_session(self, session_id: int) -> int:
        row = self.require_session(session_id)
        if str(row["status"]) != "paused":
            raise ValueError(f"只有已暂停的会话可以继续，当前状态：{row['status']}")
        return self.session_dao.update(int(session_id), status="running", end_time=None)

    def finish_session(
        self,
        session_id: int,
        *,
        status: str = "finished",
        remark: str | None = None,
    ) -> int:
        """结束会话：finished / aborted，并写入结束时间。"""
        if status not in _END_STATUSES:
            raise ValueError(f"结束状态只能是 finished / aborted：{status!r}")
        row = self.require_session(session_id)
        if str(row["status"]) not in _ACTIVE_STATUSES:
            raise ValueError(f"会话已结束，不能再结束：{row['status']}")
        fields: dict[str, Any] = {"status": status, "end_time": now_text()}
        if remark is not None:
            fields["remark"] = str(remark).strip() or None
        with self.db.transaction():
            affected = self.session_dao.update(int(session_id), **fields)
            self.trace_dao.sync_session_count(int(session_id))
        return affected

    def _transition(self, session_id: int, expected: set[str], status: str) -> int:
        # English: check-then-update happens under the same service lock/DB
        # transaction pattern; UI actions must call this instead of DAO.update.
        row = self.require_session(session_id)
        current = str(row["status"])
        if current not in expected:
            raise ValueError(f"会话状态不能从 {current} 转为 {status}")
        with self.db.transaction():
            return self.session_dao.update(int(session_id), status=status)

    # ------------------------------------------------------------------
    # 逐样本轨迹
    # ------------------------------------------------------------------
    def record_sample(
        self,
        session_id: int,
        project_id: int,
        point_id: int,
        sample: SampleMetrics,
        events: Sequence[RfEvent] = (),
        *,
        source: str = "adb",
    ) -> int:
        """写入一个采样快照；会话必须处于 running。"""
        session = self.require_session(session_id)
        if int(session["project_id"]) != int(project_id):
            raise ValueError(
                f"会话属于工程 {session['project_id']}，与轨迹工程 {project_id} 不一致"
            )
        if str(session["status"]) != "running":
            raise ValueError(f"会话当前状态为 {session['status']}，不能写入轨迹")
        point = self.point_dao.get(int(point_id))
        if point is None:
            raise RecordNotFoundError(f"采样点不存在：point_id={point_id}")
        if int(point["project_id"]) != int(project_id):
            raise ValueError(
                f"采样点 {point_id} 属于工程 {point['project_id']}，与轨迹工程 {project_id} 不一致"
            )
        row = self.build_trace_row(
            session_id=int(session_id),
            project_id=int(project_id),
            point_id=int(point_id),
            sample=sample,
            events=events,
            source=source,
        )
        with self.db.transaction():
            trace_id = self.trace_dao.insert(row)
            self.session_dao.increment_sample_count(int(session_id))
        return trace_id


    @staticmethod
    def build_trace_row(
        *,
        session_id: int,
        project_id: int,
        point_id: int | None,
        sample: SampleMetrics,
        events: Sequence[RfEvent] = (),
        source: str = "adb",
    ) -> dict[str, Any]:
        """把 SampleMetrics 展平成 t_sample_trace 的一行（纯函数，便于单测）。"""
        source_code = ensure_member(TRACE_SOURCE, source, "source")
        gnss = sample.gnss
        has_fix = bool(gnss is not None and gnss.has_fix)
        neighbors = [
            _neighbor_snapshot(neighbor, serving_earfcn=sample.earfcn)
            for neighbor in sample.neighbors
        ]
        event_rows = [event.to_params() for event in events]
        raw: dict[str, Any] = sample.as_dict()
        raw.update(
            {
                "operator": sample.operator,
                "neighbors": neighbors,
                "events": event_rows,
                "source": source_code,
            }
        )
        return {
            "session_id": int(session_id),
            "project_id": int(project_id),
            "point_id": None if point_id is None else int(point_id),
            "sample_time": sample.captured_at.strftime(TIME_FORMAT),
            "source": source_code,
            "rsrp": sample.rsrp,
            "rsrq": sample.rsrq,
            "sinr": sample.sinr,
            "rssi": sample.rssi,
            "level": _as_int(sample.level),
            "pci": _as_int(sample.pci),
            "ci": _as_int(sample.ci),
            "enb_id": _as_int(sample.enb_id),
            "tac": _as_int(sample.tac),
            "earfcn": _as_int(sample.earfcn),
            "band": sample.band,
            "bandwidth": sample.bandwidth,
            "latitude": gnss.latitude if has_fix else None,
            "longitude": gnss.longitude if has_fix else None,
            "altitude": gnss.altitude if has_fix else None,
            "speed": gnss.speed if has_fix else None,
            "bearing": gnss.bearing if has_fix else None,
            "accuracy_h": gnss.accuracy_h if has_fix else None,
            "accuracy_v": gnss.accuracy_v if has_fix else None,
            "neighbors_json": _json(neighbors),
            "events_json": _json(event_rows),
            "raw_json": _json(raw),
        }

    # ------------------------------------------------------------------
    # 采集入口（页面“开始采集轨迹”）
    # ------------------------------------------------------------------
    def collect_point(
        self,
        session_id: int,
        point_id: int,
        *,
        count: int | None = None,
        interval_ms: int | None = None,
        replace: bool = True,
        mark_done: bool = False,
        on_progress: ProgressCallback | None = None,
        stop_event: threading.Event | None = None,
    ) -> "CollectOutcome":
        """采集一个点位并把每个有效样本写入当前会话。"""
        if self.collect_service is None:
            raise RuntimeError("采集服务不可用（adb 未连接），无法采集轨迹")
        session = self.require_session(session_id)
        if str(session["status"]) != "running":
            raise ValueError(f"会话当前状态为 {session['status']}，请先继续会话再采集")
        point = self.point_dao.get(int(point_id))
        if point is None:
            raise RecordNotFoundError(f"采样点不存在：point_id={point_id}")
        project_id = int(session["project_id"])
        if int(point["project_id"]) != project_id:
            raise ValueError(f"采样点 {point_id} 不属于当前会话的工程 {project_id}")
        source = str(session["transport"] or "adb")

        def recorder(sample: SampleMetrics, events: Sequence[RfEvent]) -> None:
            row = self.build_trace_row(
                session_id=int(session_id),
                project_id=project_id,
                point_id=int(point_id),
                sample=sample,
                events=events,
                source=source,
            )
            with self.db.transaction():
                self.trace_dao.insert(row)
                self.session_dao.increment_sample_count(int(session_id))

        try:
            outcome = self.collect_service.collect_point(
                int(point_id),
                count=count,
                interval_ms=interval_ms,
                replace=replace,
                mark_done=mark_done,
                on_progress=on_progress,
                stop_event=stop_event,
                sample_callback=recorder,
            )
        finally:
            # 采集中断（操作员停止 / 设备异常）也要把会话计数校准到实际轨迹数
            self.trace_dao.sync_session_count(int(session_id))
        return outcome

    # ------------------------------------------------------------------
    # 轨迹读取 / 维护
    # ------------------------------------------------------------------
    def list_traces(
        self,
        session_id: int,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Any]:
        return self.trace_dao.list_by_session(int(session_id), limit=limit, offset=offset)

    def last_trace(self, session_id: int) -> Any | None:
        return self.trace_dao.latest_by_session(int(session_id))

    def sync_sample_count(self, session_id: int) -> int:
        return self.trace_dao.sync_session_count(int(session_id))

    def delete_session(self, session_id: int) -> int:
        """删除会话（外键级联删除轨迹）；运行中的会话必须先结束。"""
        row = self.require_session(session_id)
        if str(row["status"]) == "running":
            raise ValueError("进行中的会话不能删除，请先结束")
        return self.session_dao.delete(int(session_id))


# ----------------------------------------------------------------------
# 行数据工具
# ----------------------------------------------------------------------
def _neighbor_snapshot(neighbor: Any, *, serving_earfcn: int | None) -> dict[str, Any]:
    earfcn = _as_int(getattr(neighbor, "earfcn", None))
    same_freq = (
        None
        if earfcn is None or serving_earfcn is None
        else int(earfcn == int(serving_earfcn))
    )
    return {
        "pci": _as_int(getattr(neighbor, "pci", None)),
        "earfcn": earfcn,
        "rsrp": getattr(neighbor, "rsrp", None),
        "rsrq": getattr(neighbor, "rsrq", None),
        "rssi": getattr(neighbor, "rssi", None),
        "is_same_freq": same_freq,
    }


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)

