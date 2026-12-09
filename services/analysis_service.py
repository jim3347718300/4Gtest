"""信号分析服务：趋势数据、问题点位筛选、事件时间线。

所有 SQL 只出现在服务层（页面不拼 SQL）；返回不可变 dataclass，
方便图表、表格和后续导出复用同一份口径。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Sequence

from db.dao.sample_point_dao import SamplePointDAO
from db.database import DatabaseManager
from db.exceptions import RecordNotFoundError
from db.models import EVENT_TYPE, label_of

TREND_METRICS: dict[str, tuple[str, str]] = {
    "rsrp": ("RSRP", "dBm"),
    "sinr": ("SINR", "dB"),
    "tx_power": ("Tx Power", "dBm"),
    "rsrq": ("RSRQ", "dB"),
}

WEAK_RSRP_DBM = -105.0
INTERFERENCE_SINR_DB = 0.0
MAX_TREND_SAMPLES = 6000


@dataclass(frozen=True)
class TrendSample:
    """一条按时间排序的采样（点位 + 时刻 + 四个指标）。"""

    record_id: int
    point_id: int
    floor: str
    point_name: str
    sample_time: str
    rsrp: float | None = None
    sinr: float | None = None
    tx_power: float | None = None
    rsrq: float | None = None

    def value(self, metric: str) -> float | None:
        return getattr(self, metric, None)  # type: ignore[no-any-return]

    @property
    def label(self) -> str:
        return f"{self.floor} {self.point_name} {self.sample_time[-8:]}".strip()


@dataclass(frozen=True)
class TrendSeries:
    """图表直接消费的序列（值为 None 的点由控件断线处理）。"""

    metric: str
    label: str
    unit: str
    samples: tuple[TrendSample, ...]

    @property
    def values(self) -> tuple[float | None, ...]:
        return tuple(sample.value(self.metric) for sample in self.samples)

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(sample.label for sample in self.samples)

    @property
    def valid_count(self) -> int:
        return sum(1 for value in self.values if value is not None)

    @property
    def minimum(self) -> float | None:
        values = [value for value in self.values if value is not None]
        return round(min(values), 2) if values else None

    @property
    def maximum(self) -> float | None:
        values = [value for value in self.values if value is not None]
        return round(max(values), 2) if values else None

    @property
    def average(self) -> float | None:
        values = [value for value in self.values if value is not None]
        return round(sum(values) / len(values), 2) if values else None

    def summary(self) -> str:
        if not self.samples:
            return "当前筛选条件没有采样数据"
        if self.valid_count == 0:
            return f"{self.label}：{len(self.samples)} 条记录，但该指标没有有效值（部分机型不上报）"
        return (
            f"{self.label}：{self.valid_count} 个采样，"
            f"均值 {self.average} {self.unit}，"
            f"最低 {self.minimum} / 最高 {self.maximum} {self.unit}"
        )


@dataclass(frozen=True)
class ProblemPoint:
    """问题点位（弱覆盖 / 高干扰 / 通话失败 / 测试失败）。"""

    point_id: int
    floor: str
    point_name: str
    test_status: str
    rsrp_avg: float | None = None
    rsrp_min: float | None = None
    sinr_avg: float | None = None
    download_speed: float | None = None
    call_cnt: int = 0
    call_ok_cnt: int = 0
    event_cnt: int = 0
    issues: tuple[str, ...] = ()
    severity: int = 0

    @property
    def call_fail_cnt(self) -> int:
        return max(0, int(self.call_cnt) - int(self.call_ok_cnt))

    @property
    def issue_text(self) -> str:
        return " / ".join(self.issues) if self.issues else "正常"

    @property
    def rsrp_text(self) -> str:
        if self.rsrp_avg is None:
            return "—"
        return f"{self.rsrp_avg:g}（最低 {self.rsrp_min:g}）" if self.rsrp_min is not None else f"{self.rsrp_avg:g}"

    def as_row(self) -> list[str]:
        """表格显示用（顺序与 MonitorPage 表头一致）。"""
        return [
            self.issue_text,
            self.floor,
            self.point_name,
            self.test_status,
            self.rsrp_text,
            "—" if self.sinr_avg is None else f"{self.sinr_avg:g}",
            f"{self.call_fail_cnt}/{self.call_cnt}",
            str(self.event_cnt),
        ]


class AnalysisService:
    """只读分析：趋势、问题点位、事件时间线。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.point_dao = SamplePointDAO(db)

    # ------------------------------------------------------------------
    # 过滤选项
    # ------------------------------------------------------------------
    def floor_options(self, project_id: int | None) -> list[str]:
        if project_id is None:
            return []
        self._require_project(project_id)
        return self.point_dao.floor_list(project_id)

    def point_options(
        self, project_id: int | None, floor: str | None = None
    ) -> list[sqlite3.Row]:
        if project_id is None:
            return []
        self._require_project(project_id)
        return self.point_dao.list_by_project(project_id, floor=floor)

    # ------------------------------------------------------------------
    # 趋势
    # ------------------------------------------------------------------
    def trend(
        self,
        project_id: int,
        *,
        metric: str = "rsrp",
        floor: str | None = None,
        point_id: int | None = None,
        limit: int = MAX_TREND_SAMPLES,
    ) -> TrendSeries:
        """按采样时间顺序返回趋势；LIMIT 取最近 N 条后再正序显示。"""
        if metric not in TREND_METRICS:
            raise ValueError(f"不支持的指标：{metric!r}，可选：{', '.join(TREND_METRICS)}")
        self._require_project(project_id)
        sql = [
            "SELECT s.record_id, s.point_id, p.floor, p.point_name, s.sample_time,",
            "       s.rsrp, s.sinr, s.tx_power, s.rsrq",
            "  FROM t_lte_serving_cell s",
            "  JOIN t_sample_point p ON p.point_id = s.point_id",
            " WHERE p.project_id = :pid",
        ]
        params: dict[str, Any] = {"pid": int(project_id), "limit": max(1, int(limit))}
        if floor:
            sql.append("   AND p.floor = :floor")
            params["floor"] = str(floor)
        if point_id is not None:
            sql.append("   AND s.point_id = :point_id")
            params["point_id"] = int(point_id)
        sql.append(" ORDER BY s.sample_time DESC, s.record_id DESC LIMIT :limit")
        rows = list(self.db.query_all("".join(sql), params))
        rows.reverse()
        samples = tuple(
            TrendSample(
                record_id=int(row["record_id"]),
                point_id=int(row["point_id"]),
                floor=str(row["floor"] or ""),
                point_name=str(row["point_name"] or ""),
                sample_time=str(row["sample_time"] or ""),
                rsrp=_float(row["rsrp"]),
                sinr=_float(row["sinr"]),
                tx_power=_float(row["tx_power"]),
                rsrq=_float(row["rsrq"]),
            )
            for row in rows
        )
        label, unit = TREND_METRICS[metric]
        return TrendSeries(metric=metric, label=label, unit=unit, samples=samples)

    # ------------------------------------------------------------------
    # 问题点位
    # ------------------------------------------------------------------
    def problem_points(
        self,
        project_id: int,
        *,
        floor: str | None = None,
        include_pending: bool = False,
        weak_rsrp: float = WEAK_RSRP_DBM,
        interference_sinr: float = INTERFERENCE_SINR_DB,
    ) -> list[ProblemPoint]:
        """一键筛选所有问题点位，按严重程度 / RSRP 升序排列。"""
        self._require_project(project_id)
        sql = [
            "SELECT v.point_id, v.floor, v.point_name, v.test_status,",
            "       v.rsrp_avg, v.rsrp_min, v.sinr_avg, v.download_speed,",
            "       COALESCE(v.call_cnt, 0) AS call_cnt,",
            "       COALESCE(v.call_ok_cnt, 0) AS call_ok_cnt,",
            "       (SELECT COUNT(*) FROM t_rf_event e WHERE e.point_id = v.point_id) AS event_cnt",
            "  FROM v_point_full v",
            " WHERE v.project_id = :pid",
        ]
        params: dict[str, Any] = {"pid": int(project_id)}
        if floor:
            sql.append("   AND v.floor = :floor")
            params["floor"] = str(floor)
        sql.append(" ORDER BY v.rsrp_min IS NULL, v.rsrp_min, v.point_id")
        result: list[ProblemPoint] = []
        for row in self.db.query_all("".join(sql), params):
            status = str(row["test_status"] or "")
            rsrp_avg = _float(row["rsrp_avg"])
            rsrp_min = _float(row["rsrp_min"])
            sinr_avg = _float(row["sinr_avg"])
            call_cnt = int(row["call_cnt"] or 0)
            call_ok = int(row["call_ok_cnt"] or 0)
            issues: list[str] = []
            if (rsrp_min is not None and rsrp_min <= weak_rsrp) or (
                rsrp_avg is not None and rsrp_avg <= weak_rsrp
            ):
                issues.append("弱覆盖")
            if sinr_avg is not None and sinr_avg <= interference_sinr:
                issues.append("高干扰")
            if call_cnt > call_ok:
                issues.append("通话失败")
            if status == "failed":
                issues.append("测试失败")
            if status == "pending" and include_pending:
                issues.append("未测试")
            if not issues:
                continue
            severity = 3 if ("弱覆盖" in issues or "测试失败" in issues) else 1
            result.append(
                ProblemPoint(
                    point_id=int(row["point_id"]),
                    floor=str(row["floor"] or ""),
                    point_name=str(row["point_name"] or ""),
                    test_status=status,
                    rsrp_avg=rsrp_avg,
                    rsrp_min=rsrp_min,
                    sinr_avg=sinr_avg,
                    download_speed=_float(row["download_speed"]),
                    call_cnt=call_cnt,
                    call_ok_cnt=call_ok,
                    event_cnt=int(row["event_cnt"] or 0),
                    issues=tuple(issues),
                    severity=severity,
                )
            )
        result.sort(
            key=lambda item: (
                -item.severity,
                item.rsrp_min if item.rsrp_min is not None else 999.0,
                item.point_id,
            )
        )
        return result

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------
    def event_timeline(
        self,
        project_id: int,
        *,
        floor: str | None = None,
        limit: int = 200,
    ) -> list[sqlite3.Row]:
        self._require_project(project_id)
        sql = [
            "SELECT e.event_id, e.project_id, e.point_id, e.event_time, e.event_type,",
            "       e.event_detail, e.before_pci, e.after_pci, e.rsrp_before, e.sinr_before,",
            "       p.floor, p.point_name",
            "  FROM t_rf_event e",
            "  LEFT JOIN t_sample_point p ON p.point_id = e.point_id",
            " WHERE e.project_id = :pid",
        ]
        params: dict[str, Any] = {"pid": int(project_id), "limit": max(1, int(limit))}
        if floor:
            sql.append("   AND p.floor = :floor")
            params["floor"] = str(floor)
        sql.append(" ORDER BY e.event_time DESC, e.event_id DESC LIMIT :limit")
        return self.db.query_all("".join(sql), params)

    @staticmethod
    def describe_event(row: sqlite3.Row | dict[str, Any]) -> tuple[str, str]:
        """返回 (中文标签, 详情文本)，坏 JSON 也不会让界面崩。"""
        try:
            detail = json.loads(row["event_detail"] or "{}")
        except (KeyError, TypeError, json.JSONDecodeError):
            detail = {}
        label = detail.get("label") or label_of(
            EVENT_TYPE, row["event_type"], str(row["event_type"] or "事件")
        )
        message = detail.get("message") or ""
        return str(label), str(message)

    # ------------------------------------------------------------------
    def _require_project(self, project_id: int) -> None:
        if not self.db.query_one("SELECT 1 FROM t_project WHERE project_id = ?", (int(project_id),)):
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")


def _float(value: Any) -> float | None:
    try:
        return round(float(value), 2) if value is not None else None
    except (TypeError, ValueError):
        return None



