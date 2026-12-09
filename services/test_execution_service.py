"""自动化测试执行引擎：射频采集 -> Ping -> 速率 -> 5 次语音拨测。

设计要点：
    * 每一步单独落库，点位只有在全部步骤成功后才标记 done；
    * 断点续测通过数据库现状推断进度（射频行 / performance 字段 / 拨测序号），
      重启后不会重复采集已完成步骤；
    * 批量执行支持暂停 / 继续 / 跳过当前点位 / 停止（RunControl，线程安全）；
    * 语音质量由界面人工选择，引擎只负责拨号、保持、挂断和逐条写库。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field, fields
from typing import Any, Callable, Sequence

from collector.collect_service import CollectProgress, CollectService
from collector.config import CollectorConfig
from collector.photo_capture import PhotoCapture
from collector.network_probe import (
    DEFAULT_DOWN_URL,
    DEFAULT_UP_URL,
    AdbNetworkProbe,
    PingResult,
    SpeedResult,
)
from collector.voice_call import AdbVoiceDialer, NullVoiceDialer, VoiceCallOutcome
from db.dao.performance_dao import PerformanceDAO
from db.dao.project_dao import ProjectDAO
from db.dao.sample_point_dao import SamplePointDAO
from db.dao.serving_cell_dao import ServingCellDAO
from db.dao.voice_call_dao import VoiceCallDAO
from db.database import DatabaseManager
from db.exceptions import RecordNotFoundError
from db.models import POINT_STATUS, VOICE_QUALITY, VOICE_QUALITY_PROFILE, label_of, now_text
from services.photo_service import PointPhotoService
from services.project_service import ProjectService
from services.query_service import QueryService
from services.sample_service import SampleResultService

logger = logging.getLogger(__name__)

STAGE_PHOTO = "photo"
STAGE_RF = "rf"
STAGE_PING = "ping"
STAGE_SPEED = "speed"
STAGE_VOICE = "voice"
STAGE_DONE = "done"

STAGE_LABELS: dict[str, str] = {
    STAGE_PHOTO: "四周照片",
    STAGE_RF: "全量射频采集",
    STAGE_PING: "Ping 测试",
    STAGE_SPEED: "速率测试",
    STAGE_VOICE: "语音拨测",
    STAGE_DONE: "完成",
}

ProgressCallback = Callable[["TestProgress"], None]
QualityProvider = Callable[[int, VoiceCallOutcome], str]


# ---------------------------------------------------------------------------
# 批量控制
# ---------------------------------------------------------------------------
class RunControl:
    """暂停 / 继续 / 跳过当前 / 停止（Event 实现，可跨线程调用）。"""

    def __init__(self) -> None:
        self._gate = threading.Event()
        self._gate.set()
        self._stop = threading.Event()
        self._skip = threading.Event()

    @property
    def stop_event(self) -> threading.Event:
        return self._stop

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def paused(self) -> bool:
        return not self._gate.is_set()

    def pause(self) -> None:
        self._gate.clear()

    def resume(self) -> None:
        self._gate.set()

    def request_skip(self) -> None:
        self._skip.set()
        self._gate.set()

    def request_stop(self) -> None:
        self._stop.set()
        self._gate.set()

    def checkpoint(self) -> str:
        """返回 run / stop / skip；暂停时阻塞。"""
        while True:
            if self._stop.is_set():
                return "stop"
            if self._skip.is_set():
                self._skip.clear()
                return "skip"
            if self._gate.wait(0.2):
                return "run"

    def wait(self, seconds: float) -> str:
        """可暂停的等待；返回 run / stop / skip。"""
        deadline = time.monotonic() + max(0.0, float(seconds))
        while True:
            action = self.checkpoint()
            if action != "run":
                return action
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "run"
            self._stop.wait(min(0.2, remaining))


# ---------------------------------------------------------------------------
# 参数 / 进度 / 结果
# ---------------------------------------------------------------------------
@dataclass
class TestOptions:
    """一次执行的可调参数；None 表示沿用 CollectorConfig 默认值。"""

    sample_count: int | None = None
    sample_interval_ms: int | None = None
    ping_count: int | None = None
    ping_host: str | None = None
    call_number: str | None = None
    call_hold_s: float | None = None
    call_loops: int | None = None
    call_connect_timeout_s: float | None = None
    point_interval_s: float | None = None
    replace_rf: bool = True
    resume: bool = True
    measure_speed: bool = True
    measure_upload: bool = True
    # 可选：每个点位开始前拉起手机相机，按东/南/西/北各拍一张并记录 SHA-256
    capture_photos: bool = False


@dataclass(frozen=True)
class PointState:
    """从数据库推断出的点位完成度（断点续测的唯一依据）。"""

    point_id: int
    serving_count: int = 0
    neighbor_count: int = 0
    ping_avg: float | None = None
    ping_loss: float | None = None
    download_speed: float | None = None
    upload_speed: float | None = None
    voice_indices: tuple[int, ...] = ()
    photo_count: int = 0

    @property
    def has_rf(self) -> bool:
        return self.serving_count > 0

    @property
    def ping_done(self) -> bool:
        return self.ping_avg is not None or self.ping_loss is not None

    @property
    def speed_done(self) -> bool:
        return self.download_speed is not None

    def is_complete(
        self,
        call_loops: int,
        *,
        measure_speed: bool = True,
        require_photos: bool = False,
    ) -> bool:
        complete = (
            self.has_rf
            and self.ping_done
            and (self.speed_done or not measure_speed)
            and {index for index in self.voice_indices if 1 <= index <= call_loops}
            == set(range(1, int(call_loops) + 1))
            and (not require_photos or self.photo_count >= 4)
        )
        return complete

    def remaining_voice(self, call_loops: int) -> list[int]:
        existing = set(self.voice_indices)
        return [index for index in range(1, int(call_loops) + 1) if index not in existing]


@dataclass(frozen=True)
class TestProgress:
    """执行进度（页面收到后只做展示，不再读库）。"""

    point_id: int
    project_id: int
    floor: str
    point_name: str
    point_index: int
    point_total: int
    stage: str
    message: str
    percent: float = 0.0
    status: str = "running"
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def stage_label(self) -> str:
        return STAGE_LABELS.get(self.stage, self.stage)

    def line(self) -> str:
        if self.point_total > 1:
            prefix = f"[{self.point_index}/{self.point_total}] {self.floor} {self.point_name}"
        else:
            prefix = f"{self.floor} {self.point_name}".strip()
        return f"{prefix} · {self.stage_label} · {self.message}".strip(" ·")


@dataclass
class StepOutcome:
    """单步结果（射频/Ping/速率/单次拨测）。"""

    stage: str
    ok: bool
    message: str
    duration_s: float = 0.0
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return STAGE_LABELS.get(self.stage, self.stage)


@dataclass
class PointOutcome:
    """一个点位的完整执行结果。"""

    point_id: int
    project_id: int
    floor: str
    point_name: str
    status: str = "failed"  # done / failed / skipped / stopped
    steps: list[StepOutcome] = field(default_factory=list)
    error: str = ""
    duration_s: float = 0.0
    state: PointState | None = None

    @property
    def ok(self) -> bool:
        return self.status == "done"

    def summary(self) -> str:
        head = f"{self.floor} {self.point_name}：{label_of(POINT_STATUS, self.status, self.status)}"
        if self.error:
            head += f"（{self.error}）"
        lines = [head]
        for step in self.steps:
            mark = "✓" if step.ok else "✗"
            lines.append(f"  {mark} {step.label}：{step.message}")
        return "\n".join(lines)


class NullNetworkProbe:
    """未配置 adb 时的占位：返回明确错误，不伪造时延/速率。"""

    def ping(self, *args: Any, **kwargs: Any) -> PingResult:
        return PingResult(host=str(kwargs.get("host") or ""), error="Ping 通道不可用（adb 未连接）")

    def download(self, *args: Any, **kwargs: Any) -> SpeedResult:
        return SpeedResult(direction="download", source="none", error="速率测试通道不可用（adb 未连接）")

    def upload(self, *args: Any, **kwargs: Any) -> SpeedResult:
        return SpeedResult(direction="upload", source="none", error="上传测试通道不可用（adb 未连接）")


class TestExecutionService:
    """单点 / 批量自动化执行入口（页面只调用这里）。"""

    def __init__(
        self,
        db: DatabaseManager,
        *,
        collect_service: CollectService | None = None,
        network_probe: Any | None = None,
        voice_dialer: Any | None = None,
        config: CollectorConfig | None = None,
        sample_service: SampleResultService | None = None,
        default_options: TestOptions | None = None,
        photo_capture: Any | None = None,
        photo_service: PointPhotoService | None = None,
    ) -> None:
        self.db = db
        self.config = config or CollectorConfig.from_env()
        self.collect_service = collect_service
        self.sample_service = sample_service or SampleResultService(db)
        self.project_service = ProjectService(db)
        self.query_service = QueryService(db)
        self.point_dao = SamplePointDAO(db)
        self.project_dao = ProjectDAO(db)
        self.serving_dao = ServingCellDAO(db)
        self.performance_dao = PerformanceDAO(db)
        self.voice_dao = VoiceCallDAO(db)
        self.network_probe = network_probe or NullNetworkProbe()
        self.voice_dialer = voice_dialer or NullVoiceDialer()
        self.photo_capture = photo_capture
        self.photo_service = photo_service or PointPhotoService(db)
        self.default_options = default_options or self._options_from_config(self.config)

    @classmethod
    def from_context(
        cls,
        db: DatabaseManager,
        collect_service: CollectService | None,
        config: CollectorConfig | None = None,
    ) -> "TestExecutionService":
        """按运行上下文装配真实 adb 探测器（无 adb 时自动降级为占位）。"""
        base = config or CollectorConfig.from_env()
        probe: Any = None
        dialer: Any = None
        photo_capture: Any = None
        if collect_service is not None:
            client = collect_service.client
            probe = AdbNetworkProbe(
                client,
                ping_host=base.ping_host,
                ping_count=base.ping_count,
                download_url=base.speed_down_url or DEFAULT_DOWN_URL,
                upload_url=base.speed_up_url or DEFAULT_UP_URL,
                timeout_s=base.speed_timeout_s,
                allow_host_fallback=base.speed_host_fallback,
            )
            dialer = AdbVoiceDialer(client, poll_interval_s=2.0)
            # 四周照片与射频共用同一个 adb 连接（不额外启动 adb 进程）
            photo_capture = PhotoCapture(client, config=base)
        return cls(
            db,
            collect_service=collect_service,
            network_probe=probe,
            voice_dialer=dialer,
            config=base,
            photo_capture=photo_capture,
        )

    # ------------------------------------------------------------------
    # 参数
    # ------------------------------------------------------------------
    @staticmethod
    def _options_from_config(config: CollectorConfig) -> TestOptions:
        return TestOptions(
            sample_count=int(config.sample_count),
            sample_interval_ms=int(config.interval_ms),
            ping_count=int(config.ping_count),
            ping_host=config.ping_host,
            call_number=config.voice_number,
            call_hold_s=float(config.voice_hold_s),
            call_loops=int(config.voice_loops),
            call_connect_timeout_s=float(config.voice_connect_timeout_s),
            point_interval_s=float(config.point_interval_s),
        )

    def _merge(self, options: TestOptions | None) -> TestOptions:
        if options is None:
            return self.default_options
        base = self.default_options
        data: dict[str, Any] = {}
        for item in fields(TestOptions):
            value = getattr(options, item.name)
            if value is None:
                value = getattr(base, item.name)
            data[item.name] = value
        return TestOptions(**data)

    # ------------------------------------------------------------------
    # 进度推断（断点续测）
    # ------------------------------------------------------------------
    def inspect(self, point_id: int) -> PointState:
        """读取该点位已落库的步骤，用于跳过已完成部分。"""
        serving_count = self.serving_dao.count("point_id = ?", (int(point_id),))
        neighbor_count = int(
            self.db.query_scalar(
                "SELECT COUNT(*) FROM t_lte_neighbor_cell WHERE point_id = ?", (int(point_id),)
            )
            or 0
        )
        perf = self.performance_dao.get_by_point(int(point_id))
        voices = self.voice_dao.list_by_point(int(point_id))
        return PointState(
            point_id=int(point_id),
            serving_count=int(serving_count),
            neighbor_count=neighbor_count,
            ping_avg=_opt_float(perf["ping_avg"]) if perf is not None else None,
            ping_loss=_opt_float(perf["ping_loss"]) if perf is not None else None,
            download_speed=_opt_float(perf["download_speed"]) if perf is not None else None,
            upload_speed=_opt_float(perf["upload_speed"]) if perf is not None else None,
            voice_indices=tuple(int(row["call_index"]) for row in voices),
            photo_count=self.photo_service.count_by_point(int(point_id)),
        )

    @staticmethod
    def progress_text(state: PointState, call_loops: int) -> str:
        loops = max(1, int(call_loops))
        voice_done = len([index for index in state.voice_indices if 1 <= index <= loops])
        parts = [
            f"射频{'✓' if state.has_rf else '—'}",
            f"Ping{'✓' if state.ping_done else '—'}",
            f"速率{'✓' if state.speed_done else '—'}",
            f"拨测{voice_done}/{loops}",
        ]
        if state.photo_count:
            parts.append(f"照片{state.photo_count}/4")
        return " · ".join(parts)

    def prepare_resume(self, project_id: int) -> int:
        """把上次异常退出留下的 testing 复位为 pending，返回复位数量。"""
        with self.db.transaction():
            return self.point_dao.reset_testing_to_pending(int(project_id))

    def progress_map(self, project_id: int) -> dict[int, PointState]:
        """批量读取整个工程的点位进度（避免逐点多次查询）。"""
        points = self.point_dao.list_by_project(int(project_id))
        states: dict[int, dict[str, Any]] = {
            int(row["point_id"]): {
                "serving_count": 0,
                "neighbor_count": 0,
                "ping_avg": None,
                "ping_loss": None,
                "download_speed": None,
                "upload_speed": None,
                "voice_indices": [],
                "photo_count": 0,
            }
            for row in points
        }
        for row in self.db.query_all(
            "SELECT s.point_id, COUNT(*) AS cnt FROM t_lte_serving_cell s "
            "JOIN t_sample_point p ON p.point_id = s.point_id "
            "WHERE p.project_id = ? GROUP BY s.point_id",
            (int(project_id),),
        ):
            state = states.get(int(row["point_id"]))
            if state is not None:
                state["serving_count"] = int(row["cnt"])
        for row in self.db.query_all(
            "SELECT n.point_id, COUNT(*) AS cnt FROM t_lte_neighbor_cell n "
            "JOIN t_sample_point p ON p.point_id = n.point_id "
            "WHERE p.project_id = ? GROUP BY n.point_id",
            (int(project_id),),
        ):
            state = states.get(int(row["point_id"]))
            if state is not None:
                state["neighbor_count"] = int(row["cnt"])
        for row in self.db.query_all(
            "SELECT pf.* FROM t_performance_test pf "
            "JOIN t_sample_point p ON p.point_id = pf.point_id WHERE p.project_id = ?",
            (int(project_id),),
        ):
            state = states.get(int(row["point_id"]))
            if state is not None:
                state["ping_avg"] = _opt_float(row["ping_avg"])
                state["ping_loss"] = _opt_float(row["ping_loss"])
                state["download_speed"] = _opt_float(row["download_speed"])
                state["upload_speed"] = _opt_float(row["upload_speed"])
        for row in self.db.query_all(
            "SELECT v.point_id, v.call_index FROM t_voice_call_test v "
            "JOIN t_sample_point p ON p.point_id = v.point_id WHERE p.project_id = ? "
            "ORDER BY v.point_id, v.call_index",
            (int(project_id),),
        ):
            state = states.get(int(row["point_id"]))
            if state is not None:
                state["voice_indices"].append(int(row["call_index"]))
        for row in self.db.query_all(
            "SELECT ph.point_id, COUNT(*) AS cnt FROM t_point_photo ph "
            "JOIN t_sample_point p ON p.point_id = ph.point_id "
            "WHERE p.project_id = ? GROUP BY ph.point_id",
            (int(project_id),),
        ):
            state = states.get(int(row["point_id"]))
            if state is not None:
                state["photo_count"] = int(row["cnt"])
        return {
            point_id: PointState(
                point_id=point_id,
                serving_count=int(value["serving_count"]),
                neighbor_count=int(value["neighbor_count"]),
                ping_avg=value["ping_avg"],
                ping_loss=value["ping_loss"],
                download_speed=value["download_speed"],
                upload_speed=value["upload_speed"],
                voice_indices=tuple(value["voice_indices"]),
                photo_count=int(value["photo_count"]),
            )
            for point_id, value in states.items()
        }

    # ------------------------------------------------------------------
    # 批量 / 单点入口
    # ------------------------------------------------------------------
    def run_points(
        self,
        project_id: int,
        *,
        point_ids: Sequence[int] | None = None,
        floors: Sequence[str] | None = None,
        options: TestOptions | None = None,
        control: RunControl | None = None,
        on_progress: ProgressCallback | None = None,
        quality_provider: QualityProvider | None = None,
    ) -> list[PointOutcome]:
        """按楼层 / 点位列表顺序执行批量测试，支持暂停/继续/跳过/停止。"""
        opts = self._merge(options)
        control = control or RunControl()
        self.project_service.require_project(int(project_id))
        if opts.resume:
            self.prepare_resume(int(project_id))
        rows = self._select_points(int(project_id), point_ids, floors)
        total = len(rows)
        outcomes: list[PointOutcome] = []
        for position, row in enumerate(rows, start=1):
            if control.stopped:
                break
            point_id = int(row["point_id"])
            if opts.resume and str(row["test_status"]) == "skipped":
                outcome = PointOutcome(
                    point_id=point_id,
                    project_id=int(row["project_id"]),
                    floor=str(row["floor"] or ""),
                    point_name=str(row["point_name"] or ""),
                    status="skipped",
                    steps=[StepOutcome(STAGE_DONE, True, "操作员曾标记跳过，断点续测不再执行")],
                )
                outcomes.append(outcome)
                self._emit(
                    on_progress,
                    row,
                    position,
                    total,
                    STAGE_DONE,
                    "已跳过，保持跳过状态",
                    percent=100.0,
                    status="skipped",
                )
                continue
            if opts.resume and str(row["test_status"]) == "done":
                state = self.inspect(point_id)
                if state.is_complete(
                    int(opts.call_loops or 1),
                    measure_speed=opts.measure_speed,
                    require_photos=bool(opts.capture_photos),
                ):
                    outcome = PointOutcome(
                        point_id=point_id,
                        project_id=int(row["project_id"]),
                        floor=str(row["floor"] or ""),
                        point_name=str(row["point_name"] or ""),
                        status="skipped",
                        steps=[StepOutcome(STAGE_DONE, True, "已完成，断点续测跳过")],
                        state=state,
                    )
                    outcomes.append(outcome)
                    self._emit(
                        on_progress,
                        row,
                        position,
                        total,
                        STAGE_DONE,
                        "已完成，跳过",
                        percent=100.0,
                        status="skipped",
                    )
                    continue
            outcome = self._run_point(
                row,
                opts,
                control,
                on_progress,
                quality_provider,
                point_index=position,
                point_total=total,
            )
            outcomes.append(outcome)
            if outcome.status == "stopped":
                break
            if position < total:
                action = control.wait(float(opts.point_interval_s or 0.0))
                if action == "stop":
                    break
        return outcomes

    def run_point(
        self,
        point_id: int,
        *,
        options: TestOptions | None = None,
        control: RunControl | None = None,
        on_progress: ProgressCallback | None = None,
        quality_provider: QualityProvider | None = None,
    ) -> PointOutcome:
        row = self.point_dao.get(int(point_id))
        if row is None:
            raise RecordNotFoundError(f"采样点不存在：point_id={point_id}")
        opts = self._merge(options)
        return self._run_point(
            row,
            opts,
            control or RunControl(),
            on_progress,
            quality_provider,
            point_index=1,
            point_total=1,
        )

    def _select_points(
        self,
        project_id: int,
        point_ids: Sequence[int] | None,
        floors: Sequence[str] | None,
    ) -> list[Any]:
        if point_ids:
            rows: list[Any] = []
            for value in point_ids:
                row = self.point_dao.get(int(value))
                if row is not None and int(row["project_id"]) == int(project_id):
                    rows.append(row)
            return rows
        rows = list(self.point_dao.list_by_project(int(project_id)))
        if floors:
            wanted = {str(item) for item in floors if str(item)}
            rows = [row for row in rows if str(row["floor"] or "") in wanted]
        rows.sort(key=lambda row: (self._floor_key(str(row["floor"] or "")), int(row["point_id"])))
        return rows

    @staticmethod
    def _floor_key(floor: str) -> tuple[int, Any]:
        text = floor.strip().upper()
        if text.startswith("B") and text[1:].isdigit():
            return (0, int(text[1:]))
        if text.endswith("F") and text[:-1].isdigit():
            return (1, int(text[:-1]))
        return (2, text)

    # ------------------------------------------------------------------
    # 单点执行
    # ------------------------------------------------------------------
    def _run_point(
        self,
        row: Any,
        opts: TestOptions,
        control: RunControl,
        on_progress: ProgressCallback | None,
        quality_provider: QualityProvider | None,
        *,
        point_index: int,
        point_total: int,
    ) -> PointOutcome:
        point_id = int(row["point_id"])
        project_id = int(row["project_id"])
        started = time.perf_counter()
        steps: list[StepOutcome] = []

        def emit(
            stage: str,
            message: str,
            percent: float,
            status: str = "running",
            extra: dict[str, Any] | None = None,
        ) -> None:
            self._emit(
                on_progress,
                row,
                point_index,
                point_total,
                stage,
                message,
                percent=percent,
                status=status,
                extra=extra,
            )

        def finish(status: str, error: str = "") -> PointOutcome:
            state = self.inspect(point_id)
            outcome = PointOutcome(
                point_id=point_id,
                project_id=project_id,
                floor=str(row["floor"] or ""),
                point_name=str(row["point_name"] or ""),
                status=status,
                steps=steps,
                error=error,
                duration_s=round(time.perf_counter() - started, 2),
                state=state,
            )
            if status == "done":
                emit(STAGE_DONE, "全部步骤完成", 100.0, status="done")
            elif status == "failed":
                emit(STAGE_DONE, error or "执行失败", 100.0, status="failed")
            elif status == "skipped":
                emit(STAGE_DONE, error or "已跳过", 100.0, status="skipped")
            elif status == "stopped":
                emit(STAGE_DONE, "已停止，进度已保留", 100.0, status="stopped")
            return outcome

        def fail(stage: str, message: str) -> PointOutcome:
            steps.append(StepOutcome(stage, False, message))
            self._mark_failed(point_id)
            return finish("failed", message)

        def pause_or_skip() -> PointOutcome | None:
            action = control.checkpoint()
            if action == "stop":
                self.project_service.set_point_status(point_id, "pending")
                return finish("stopped", "操作员停止")
            if action == "skip":
                self.project_service.set_point_status(point_id, "skipped")
                steps.append(StepOutcome(STAGE_DONE, True, "操作员跳过当前点位"))
                return finish("skipped", "操作员跳过")
            return None

        self.project_service.set_point_status(point_id, "testing")
        state = self.inspect(point_id) if opts.resume else PointState(point_id=point_id)
        loops = max(1, int(opts.call_loops or 1))
        if opts.resume and state.is_complete(
            loops,
            measure_speed=opts.measure_speed,
            require_photos=bool(opts.capture_photos),
        ):
            steps.append(StepOutcome(STAGE_DONE, True, "该点位已完成，断点续测跳过"))
            self.project_service.set_point_status(point_id, "done")
            return finish("done")

        early = pause_or_skip()
        if early is not None:
            return early

        # ------------------------------------------------------------------
        # 0) 四周照片（可选，默认关闭）：先拍照再采射频，
        #    中途取消也只会少一组照片，不影响后面已完成的射频/性能数据。
        # ------------------------------------------------------------------
        if opts.capture_photos:
            if opts.resume and state.photo_count >= 4:
                steps.append(
                    StepOutcome(
                        STAGE_PHOTO,
                        True,
                        f"断点续测：已有 {state.photo_count} 张四周照片，跳过拍摄",
                        data={"skipped": True},
                    )
                )
                emit(STAGE_PHOTO, "四周照片已完成，跳过", 4.0, extra={"skipped": True})
            elif self.photo_capture is None:
                steps.append(StepOutcome(STAGE_PHOTO, False, "四周照片不可用（adb 未连接）"))
                emit(STAGE_PHOTO, "四周照片不可用（adb 未连接），继续射频采集", 4.0)
            else:
                emit(
                    STAGE_PHOTO,
                    "请按手机提示朝向东/南/西/北各拍一张…",
                    2.0,
                    extra={"done": 0, "total": 4},
                )
                photo_started = time.perf_counter()

                def photo_progress(done: int, total: int, message: str) -> None:
                    percent = 2.0 + 3.0 * (int(done) / max(1, int(total)))
                    emit(
                        STAGE_PHOTO,
                        message,
                        percent,
                        extra={"done": int(done), "total": int(total)},
                    )

                try:
                    project_row = self.project_dao.get(project_id)
                    captured = self.photo_capture.capture(
                        point_id,
                        point_name=str(row["point_name"] or ""),
                        project_no=str(project_row["project_no"]) if project_row is not None else "",
                        floor=str(row["floor"] or ""),
                        stop_event=control.stop_event,
                        on_progress=photo_progress,
                    )
                except Exception as exc:  # noqa: BLE001 - 照片失败不能拖垮整点测试
                    logger.exception("四周照片采集异常：point_id=%s", point_id)
                    steps.append(StepOutcome(STAGE_PHOTO, False, f"四周照片失败：{exc}"))
                    emit(STAGE_PHOTO, f"四周照片失败：{exc}（继续射频采集）", 5.0)
                else:
                    if captured.ok:
                        saved = self.photo_service.save_capture(point_id, captured)
                        message = captured.summary()
                        steps.append(
                            StepOutcome(
                                STAGE_PHOTO,
                                True,
                                message,
                                round(time.perf_counter() - photo_started, 2),
                                {"saved": saved, "folder": captured.folder},
                            )
                        )
                        emit(STAGE_PHOTO, message, 5.0, extra={"saved": saved})
                        state = self.inspect(point_id)
                    else:
                        # 未勾选以外的原因（取消 / 版本过低 / 超时）只记提示，继续测试
                        steps.append(StepOutcome(STAGE_PHOTO, False, captured.message))
                        emit(STAGE_PHOTO, f"{captured.message}（继续射频采集）", 5.0)
                early = pause_or_skip()
                if early is not None:
                    return early

        # ------------------------------------------------------------------
        # 1) 全量射频采集
        # ------------------------------------------------------------------
        if opts.resume and state.has_rf:
            steps.append(
                StepOutcome(
                    STAGE_RF,
                    True,
                    f"断点续测：已有 {state.serving_count} 条射频记录，跳过采集",
                    data={"skipped": True, "serving": state.serving_count},
                )
            )
            emit(STAGE_RF, f"已有 {state.serving_count} 条射频记录，跳过", 40.0, extra={"skipped": True})
        else:
            if self.collect_service is None:
                return fail(STAGE_RF, "采集服务不可用（adb 未连接）")
            emit(STAGE_RF, "开始全量射频采集…", 5.0)
            rf_started = time.perf_counter()

            def rf_progress(progress: CollectProgress) -> None:
                total = max(1, int(progress.total or 1))
                percent = 5.0 + 35.0 * min(progress.index, total) / total
                message = progress.message or (
                    f"RSRP={progress.rsrp}dBm SINR={progress.sinr}dB "
                    f"PCI={progress.pci if progress.pci is not None else '—'}"
                )
                emit(
                    STAGE_RF,
                    f"[{progress.index}/{progress.total}] {message}",
                    percent,
                    extra={
                        "rsrp": progress.rsrp,
                        "sinr": progress.sinr,
                        "pci": progress.pci,
                        "band": progress.band,
                        "earfcn": progress.earfcn,
                    },
                )

            try:
                collected = self.collect_service.collect_point(
                    point_id,
                    count=opts.sample_count,
                    interval_ms=opts.sample_interval_ms,
                    replace=opts.replace_rf,
                    mark_done=False,
                    on_progress=rf_progress,
                    stop_event=control.stop_event,
                )
            except Exception as exc:  # noqa: BLE001 - 采集中断要保留现场
                logger.exception("自动化测试射频采集失败：point_id=%s", point_id)
                return fail(STAGE_RF, f"射频采集失败：{exc}")
            rf_message = (
                f"服务小区 {collected.serving_rows} 行 / 邻区 {collected.neighbor_rows} 行 / "
                f"事件 {collected.event_count} 条"
                f"（有效样本 {collected.valid_samples}/{collected.requested_samples}）"
            )
            # 采集告警（如「APK 版本过低、未记录 GPS 坐标」）要带到执行页，而不是只留在日志里
            warnings = list(getattr(collected, "warnings", None) or [])
            if warnings:
                rf_message += f"（{'；'.join(warnings)}）"
            steps.append(
                StepOutcome(
                    STAGE_RF,
                    True,
                    rf_message,
                    round(time.perf_counter() - rf_started, 2),
                    {"valid_samples": collected.valid_samples, "events": collected.event_count},
                )
            )
            state = self.inspect(point_id)

        early = pause_or_skip()
        if early is not None:
            return early

        # ------------------------------------------------------------------
        # 2) Ping
        # ------------------------------------------------------------------
        if opts.resume and state.ping_done:
            steps.append(
                StepOutcome(STAGE_PING, True, "断点续测：Ping 已完成，跳过", data={"skipped": True})
            )
            emit(STAGE_PING, "Ping 已完成，跳过", 45.0, extra={"skipped": True})
        else:
            emit(STAGE_PING, f"Ping {opts.ping_host}（{opts.ping_count} 次）…", 42.0)
            ping_started = time.perf_counter()
            ping = self.network_probe.ping(opts.ping_host, count=opts.ping_count)
            if not ping.ok:
                return fail(STAGE_PING, f"Ping 失败：{ping.error or '无回复'}")
            self._save_performance(point_id, ping_avg=ping.avg_ms, ping_loss=ping.loss_percent)
            steps.append(
                StepOutcome(
                    STAGE_PING,
                    True,
                    f"平均 {ping.avg_ms}ms，丢包 "
                    f"{ping.loss_percent if ping.loss_percent is not None else 0}%"
                    f"（{ping.received}/{ping.sent}）",
                    round(time.perf_counter() - ping_started, 2),
                    {"avg_ms": ping.avg_ms, "loss": ping.loss_percent},
                )
            )
            state = self.inspect(point_id)

        early = pause_or_skip()
        if early is not None:
            return early

        # ------------------------------------------------------------------
        # 3) 速率测试（下载必须成功；上传失败只记提示，不阻断验收）
        # ------------------------------------------------------------------
        if not opts.measure_speed:
            steps.append(StepOutcome(STAGE_SPEED, True, "已关闭速率测试", data={"skipped": True}))
            emit(STAGE_SPEED, "已关闭速率测试", 60.0, extra={"skipped": True})
        elif opts.resume and state.speed_done:
            steps.append(
                StepOutcome(STAGE_SPEED, True, "断点续测：速率已完成，跳过", data={"skipped": True})
            )
            emit(STAGE_SPEED, "速率已完成，跳过", 60.0, extra={"skipped": True})
        else:
            emit(STAGE_SPEED, "开始速率测试（下载）…", 52.0)
            speed_started = time.perf_counter()
            download = self.network_probe.download(timeout_s=self.config.speed_timeout_s)
            if not download.ok:
                return fail(STAGE_SPEED, f"下载速率测试失败：{download.error or '无数据'}")
            upload = None
            warnings: list[str] = []
            if opts.measure_upload:
                emit(STAGE_SPEED, "开始速率测试（上传）…", 58.0)
                upload = self.network_probe.upload(timeout_s=self.config.speed_timeout_s)
                if not upload.ok:
                    warnings.append(f"上传失败：{upload.error or '无数据'}")
                elif upload.source == "host-fallback":
                    warnings.append("上传由电脑主机兜底，非手机侧速率")
            self._save_performance(
                point_id,
                download_speed=download.mbps,
                upload_speed=upload.mbps if upload is not None and upload.ok else None,
            )
            if download.source == "host-fallback":
                warnings.append("下载由电脑主机兜底，非手机侧速率")
            steps.append(
                StepOutcome(
                    STAGE_SPEED,
                    True,
                    f"下载 {download.mbps} Mbps / "
                    f"上传 {upload.mbps if upload is not None and upload.ok else '—'} Mbps"
                    + (f"（{'；'.join(warnings)}）" if warnings else ""),
                    round(time.perf_counter() - speed_started, 2),
                    {
                        "download": download.mbps,
                        "upload": upload.mbps if upload is not None and upload.ok else None,
                        "source": download.source,
                    },
                )
            )
            state = self.inspect(point_id)

        early = pause_or_skip()
        if early is not None:
            return early

        # ------------------------------------------------------------------
        # 4) 语音拨测（逐条写库，人工选择质量）
        # ------------------------------------------------------------------
        existing = set(state.voice_indices)
        if existing:
            steps.append(
                StepOutcome(
                    STAGE_VOICE,
                    True,
                    f"断点续测：已有拨测序号 {sorted(existing)}，从缺失序号继续",
                    data={"existing": sorted(existing), "skipped": True},
                )
            )
        number = str(opts.call_number or "").strip()
        if not number:
            return fail(STAGE_VOICE, "拨测号码为空：请先在执行页填写拨测号码")
        for call_index in range(1, loops + 1):
            if call_index in existing:
                continue
            early = pause_or_skip()
            if early is not None:
                return early
            percent = 65.0 + 30.0 * (call_index - 1) / loops
            emit(STAGE_VOICE, f"第 {call_index}/{loops} 次拨测：正在拨打 {number}…", percent)

            def on_tick(phase: str, state_value: int | None, elapsed: float) -> None:
                phase_label = {"connecting": "等待接通", "holding": "保持通话"}.get(phase, phase)
                emit(
                    STAGE_VOICE,
                    f"第 {call_index}/{loops} 次拨测：{phase_label}，"
                    f"通话状态={state_value if state_value is not None else '—'}，"
                    f"已保持 {elapsed:g}s",
                    percent,
                )

            try:
                call = self.voice_dialer.run_call(
                    call_index,
                    number,
                    hold_s=float(opts.call_hold_s or 30.0),
                    connect_timeout_s=float(opts.call_connect_timeout_s or 30.0),
                    stop_event=control.stop_event,
                    on_tick=on_tick,
                )
            except Exception as exc:  # noqa: BLE001 - 拨测异常按失败处理并保留现场
                logger.exception("第 %s 次语音拨测异常：point_id=%s", call_index, point_id)
                return fail(STAGE_VOICE, f"第 {call_index} 次拨测异常：{exc}")

            if call.aborted:
                self.project_service.set_point_status(point_id, "pending")
                return finish("stopped", "操作员停止（通话已挂断）")
            if not call.dialed and call.error:
                return fail(STAGE_VOICE, f"第 {call_index} 次拨号失败：{call.error}")

            choice = self._resolve_quality(call_index, call, quality_provider)
            mos, result_code = VOICE_QUALITY_PROFILE[choice]
            if call.result == "dropped":
                result_code = "dropped"
            elif call.result == "no_answer":
                result_code = "no_answer"
            try:
                with self.db.transaction():
                    self.voice_dao.upsert_call(
                        {
                            "point_id": point_id,
                            "call_index": call_index,
                            "call_duration": float(call.duration_s),
                            "call_quality": float(mos),
                            "call_result": result_code,
                            "test_time": now_text(),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                return fail(STAGE_VOICE, f"第 {call_index} 次拨测结果写库失败：{exc}")
            steps.append(
                StepOutcome(
                    STAGE_VOICE,
                    True,
                    f"第 {call_index} 次：{VOICE_QUALITY.get(choice, choice)}，"
                    f"{call.duration_s:g}s，结果 {result_code}"
                    + (f"，{call.error}" if call.error and call.result == "no_answer" else ""),
                    float(call.duration_s),
                    {
                        "index": call_index,
                        "quality": choice,
                        "mos": mos,
                        "result": result_code,
                        "duration": call.duration_s,
                    },
                )
            )
            emit(
                STAGE_VOICE,
                f"第 {call_index}/{loops} 次完成：{VOICE_QUALITY.get(choice, choice)} "
                f"（{call.duration_s:g}s，{result_code}）",
                65.0 + 30.0 * call_index / loops,
                extra={"quality": choice, "mos": mos, "result": result_code},
            )

        state = self.inspect(point_id)
        if not state.is_complete(loops, measure_speed=opts.measure_speed):
            return fail(STAGE_DONE, "步骤未全部完成，已保留现场供断点续测")
        self.project_service.set_point_status(point_id, "done")
        self.project_dao.touch(project_id)
        return finish("done")

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    @staticmethod
    def _emit(
        on_progress: ProgressCallback | None,
        row: Any,
        point_index: int,
        point_total: int,
        stage: str,
        message: str,
        *,
        percent: float,
        status: str = "running",
        extra: dict[str, Any] | None = None,
    ) -> None:
        if on_progress is None:
            return
        try:
            on_progress(
                TestProgress(
                    point_id=int(row["point_id"]),
                    project_id=int(row["project_id"]),
                    floor=str(row["floor"] or ""),
                    point_name=str(row["point_name"] or ""),
                    point_index=int(point_index),
                    point_total=int(point_total),
                    stage=stage,
                    message=str(message),
                    percent=round(float(percent), 1),
                    status=status,
                    extra=dict(extra or {}),
                )
            )
        except Exception:  # pragma: no cover - 回调异常不能中断采集
            logger.exception("测试进度回调异常")

    def _save_performance(self, point_id: int, **fields: Any) -> None:
        """分步合并写 performance：只更新本次提供的字段，保留已写好的其他步骤。"""
        current = self.performance_dao.get_by_point(int(point_id))
        data: dict[str, Any] = dict(current) if current is not None else {"point_id": int(point_id)}
        data.pop("perf_id", None)
        for key, value in fields.items():
            if value is not None:
                data[key] = value
        data["test_time"] = now_text()
        with self.db.transaction():
            self.performance_dao.upsert_by_point(data)

    def _mark_failed(self, point_id: int) -> None:
        try:
            self.project_service.set_point_status(int(point_id), "failed")
        except Exception:  # pragma: no cover - 数据库不可用时只能记日志
            logger.exception("标记点位失败状态出错：point_id=%s", point_id)

    @staticmethod
    def _suggested_quality(call: VoiceCallOutcome) -> str:
        if call.result == "dropped":
            return "dropped"
        if call.result == "no_answer" or not call.connected:
            return "no_answer"
        return "clear"

    def _resolve_quality(
        self,
        index: int,
        call: VoiceCallOutcome,
        provider: QualityProvider | None,
    ) -> str:
        suggested = self._suggested_quality(call)
        if provider is None:
            return suggested
        try:
            choice = str(provider(index, call))
        except Exception:  # pragma: no cover - 界面弹窗取消/异常时回落
            logger.exception("人工选择通话质量失败，使用默认值")
            return suggested
        return choice if choice in VOICE_QUALITY_PROFILE else suggested


def _opt_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None










