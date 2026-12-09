"""楼层配置 + 点位模板 + 批量初始化（采样点配置模块的业务层）。

现场规范（写死在常量里，界面只展示不重算）：
    1. 底层、顶层必测；
    2. 中间层每隔 3~4 层抽测一层（默认 3，可在界面上切到 4）；
    3. 每层默认 9 个固定点位 + 3 个自定义点位，点位名称可改、可增删。

初始化幂等：UNIQUE(project_id, floor, point_name) + INSERT OR IGNORE，
重复点「批量初始化」只会补新增的点位，不会报错也不会覆盖已测状态。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from db.database import DatabaseManager
from db.dao.project_dao import ProjectDAO
from db.dao.sample_point_dao import SamplePointDAO
from db.exceptions import RecordNotFoundError
from db.models import POINT_TYPE, ensure_member

DEFAULT_INTERVAL = 3
ALLOWED_INTERVALS = (3, 4)
MAX_FLOORS = 200

_FLOOR_RE = re.compile(r"^(?:(?P<basement>[Bb])(?P<base_no>\d{1,2})|(?P<above>\d{1,3}))[Ff]?$")


# ---------------------------------------------------------------------------
# 楼层
# ---------------------------------------------------------------------------
@dataclass(frozen=True, order=True)
class Floor:
    """楼层：地下为负数（B2 = -2），地上为正数（3F = 3）。"""

    level: int

    def __post_init__(self) -> None:
        if int(self.level) == 0 or abs(int(self.level)) > 99:
            raise ValueError(f"楼层号非法：{self.level}（B1~B99 / 1F~99F）")

    @property
    def name(self) -> str:
        return f"B{-self.level}" if self.level < 0 else f"{self.level}F"

    @property
    def is_basement(self) -> bool:
        return self.level < 0

    @property
    def kind_label(self) -> str:
        return "地下层" if self.is_basement else "地上层"

    def __str__(self) -> str:  # pragma: no cover - 仅调试用
        return self.name

    @classmethod
    def parse(cls, name: str) -> "Floor":
        text = str(name or "").strip().replace(" ", "").upper()
        if not text:
            raise ValueError("楼层名称不能为空")
        match = _FLOOR_RE.match(text)
        if match is None:
            raise ValueError(f"无法识别的楼层名称：{name!r}（示例：B2、1F、12F）")
        if match.group("basement") is not None:
            return cls(-int(match.group("base_no")))
        return cls(int(match.group("above")))



def pick_test_floors(floors: Sequence[Floor], interval: int = DEFAULT_INTERVAL) -> list[Floor]:
    """按规范挑出必测/抽测楼层：底层 + 顶层 + 自顶向下每隔 interval 层。"""
    if interval not in ALLOWED_INTERVALS:
        raise ValueError(f"抽测间隔只能是 {' / '.join(map(str, ALLOWED_INTERVALS))} 层：{interval}")
    ordered = sorted(set(floors))
    if not ordered:
        return []
    if len(ordered) <= 2:
        return list(ordered)
    selected = {0, len(ordered) - 1}
    index = len(ordered) - 1
    while index - interval > 0:
        index -= interval
        selected.add(index)
    return [ordered[i] for i in sorted(selected)]


@dataclass
class FloorPlan:
    """楼层清单 + 抽测间隔（界面上的「楼层配置」卡片就是它的视图）。"""

    floors: list[Floor] = field(default_factory=list)
    interval: int = DEFAULT_INTERVAL

    def __post_init__(self) -> None:
        self.floors = sorted(set(self.floors))
        if self.interval not in ALLOWED_INTERVALS:
            raise ValueError(f"抽测间隔只能是 3 或 4 层：{self.interval}")

    # ------------------------------------------------------------------
    # 构造
    # ------------------------------------------------------------------
    @classmethod
    def from_counts(
        cls, basement_count: int = 0, above_count: int = 0, interval: int = DEFAULT_INTERVAL
    ) -> "FloorPlan":
        """按「地下 n 层 + 地上 m 层」生成连续楼层。"""
        basement = int(basement_count)
        above = int(above_count)
        if basement < 0 or above < 0:
            raise ValueError("楼层数量不能为负数")
        if basement + above == 0:
            raise ValueError("至少要配置一层（地下层或地上层）")
        if basement + above > MAX_FLOORS:
            raise ValueError(f"楼层总数不能超过 {MAX_FLOORS} 层")
        floors = [Floor(-level) for level in range(basement, 0, -1)]
        floors += [Floor(level) for level in range(1, above + 1)]
        return cls(floors=floors, interval=interval)

    @classmethod
    def from_names(cls, names: Iterable[str], interval: int = DEFAULT_INTERVAL) -> "FloorPlan":
        floors: list[Floor] = []
        for name in names:
            floor = Floor.parse(name)
            if floor not in floors:
                floors.append(floor)
        return cls(floors=floors, interval=interval)

    # ------------------------------------------------------------------
    # 增删
    # ------------------------------------------------------------------
    def add(self, name: str) -> Floor:
        floor = Floor.parse(name)
        if floor in self.floors:
            raise ValueError(f"楼层已存在：{floor.name}")
        self.floors = sorted(set(self.floors) | {floor})
        return floor

    def remove(self, name: str | Floor) -> Floor:
        floor = name if isinstance(name, Floor) else Floor.parse(name)
        if floor not in self.floors:
            raise ValueError(f"楼层不存在：{floor.name}")
        self.floors = [item for item in self.floors if item != floor]
        return floor

    # ------------------------------------------------------------------
    # 规范
    # ------------------------------------------------------------------
    @property
    def selected(self) -> list[Floor]:
        return pick_test_floors(self.floors, self.interval)

    @property
    def bottom(self) -> Floor | None:
        return self.floors[0] if self.floors else None

    @property
    def top(self) -> Floor | None:
        return self.floors[-1] if self.floors else None

    def is_required(self, floor: Floor) -> bool:
        return floor in (self.bottom, self.top)

    def is_selected(self, floor: Floor) -> bool:
        return floor in self.selected

    def mark_label(self, floor: Floor) -> str:
        if floor == self.bottom:
            return "底层必测"
        if floor == self.top:
            return "顶层必测"
        if floor in self.selected:
            return "抽测层"
        return ""

    def rule_text(self) -> str:
        return (
            f"底层/顶层必测；中间层每隔 {self.interval} 层抽测一层"
            f"（共 {len(self.floors)} 层，推荐 {len(self.selected)} 层）"
        )

    def names(self) -> list[str]:
        return [floor.name for floor in self.floors]


# ---------------------------------------------------------------------------
# 点位模板
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PointTemplate:
    """一个点位模板：名称 + 点位类型（英文码，见 db.models.POINT_TYPE）。"""

    name: str
    point_type: str = "indoor"
    location_desc: str = ""
    custom: bool = False


# 9 个固定点位 + 3 个自定义点位（顺序即批量写入顺序，现场按这个顺序测）
DEFAULT_POINT_TEMPLATES: tuple[PointTemplate, ...] = (
    PointTemplate("窗口", "indoor", "靠窗位置，室外信号泄漏点"),
    PointTemplate("走廊近端", "corridor", "走廊靠近电梯厅一侧"),
    PointTemplate("走廊中点", "corridor", "走廊中部"),
    PointTemplate("走廊远端", "corridor", "走廊尽头"),
    PointTemplate("安全楼梯", "corridor", "消防楼梯间"),
    PointTemplate("中厅", "public", "楼层中庭 / 大堂"),
    PointTemplate("VIP区", "indoor", "VIP 房间 / 接待区"),
    PointTemplate("转角", "public", "走廊转角"),
    PointTemplate("人员密集区", "public", "工位密集区 / 会议区"),
    PointTemplate("自定义点位1", "other", "", True),
    PointTemplate("自定义点位2", "other", "", True),
    PointTemplate("自定义点位3", "other", "", True),
)

FIXED_TEMPLATE_COUNT = 9


def default_templates() -> list[PointTemplate]:
    return list(DEFAULT_POINT_TEMPLATES)


@dataclass
class TemplateSet:
    """一层楼要生成的点位清单（界面「点位模板」表格的数据模型）。"""

    templates: list[PointTemplate] = field(default_factory=default_templates)

    # ------------------------------------------------------------------
    # 校验
    # ------------------------------------------------------------------
    def validate(self) -> "TemplateSet":
        if not self.templates:
            raise ValueError("点位模板不能为空，至少保留一个点位")
        seen: set[str] = set()
        for index, item in enumerate(self.templates, start=1):
            name = str(item.name or "").strip()
            if not name:
                raise ValueError(f"第 {index} 个点位名称不能为空")
            if name in seen:
                raise ValueError(f"点位名称重复：{name}")
            seen.add(name)
            ensure_member(POINT_TYPE, item.point_type or "other", "point_type")
        return self

    def names(self) -> list[str]:
        return [str(item.name).strip() for item in self.templates]

    # ------------------------------------------------------------------
    # 编辑
    # ------------------------------------------------------------------
    def rename(self, index: int, new_name: str) -> None:
        self._check_index(index)
        name = str(new_name or "").strip()
        if not name:
            raise ValueError("点位名称不能为空")
        others = {item.name for i, item in enumerate(self.templates) if i != index}
        if name in others:
            raise ValueError(f"点位名称重复：{name}")
        current = self.templates[index]
        self.templates[index] = PointTemplate(name, current.point_type, current.location_desc, current.custom)

    def set_type(self, index: int, point_type: str) -> None:
        self._check_index(index)
        code = ensure_member(POINT_TYPE, point_type, "point_type")
        current = self.templates[index]
        self.templates[index] = PointTemplate(current.name, code, current.location_desc, current.custom)

    def add(self, name: str, point_type: str = "other", location_desc: str = "") -> PointTemplate:
        item = PointTemplate(
            str(name or "").strip(),
            ensure_member(POINT_TYPE, point_type, "point_type"),
            str(location_desc or "").strip(),
            True,
        )
        if not item.name:
            raise ValueError("点位名称不能为空")
        if item.name in self.names():
            raise ValueError(f"点位名称重复：{item.name}")
        self.templates.append(item)
        return item

    def remove(self, index: int) -> PointTemplate:
        self._check_index(index)
        if len(self.templates) <= 1:
            raise ValueError("至少要保留一个点位")
        return self.templates.pop(index)

    def reset(self) -> None:
        self.templates = default_templates()

    def _check_index(self, index: int) -> None:
        if not 0 <= index < len(self.templates):
            raise IndexError(f"点位序号越界：{index}")

    # ------------------------------------------------------------------
    # 落库
    # ------------------------------------------------------------------
    def rows(self, project_id: int, floor: str) -> list[dict[str, object]]:
        return [
            {
                "project_id": int(project_id),
                "floor": str(floor),
                "point_name": item.name,
                "point_type": item.point_type,
                "location_desc": item.location_desc,
                "test_status": "pending",
            }
            for item in self.templates
        ]


# ---------------------------------------------------------------------------
# 批量初始化
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class InitResult:
    """一次批量初始化的结果（界面用来提示「新增 / 跳过」）。"""

    project_id: int
    floors: tuple[str, ...]
    inserted: int
    skipped: int
    per_floor: dict[str, int]

    @property
    def total(self) -> int:
        return self.inserted + self.skipped

    def summary(self) -> str:
        if self.total == 0:
            return "没有可写入的点位（请检查楼层与点位模板）"
        return (
            f"批量初始化完成：{len(self.floors)} 层 × 模板，共 {self.total} 条记录，"
            f"新增 {self.inserted} 条，已存在跳过 {self.skipped} 条"
        )


class PointTemplateService:
    """楼层 / 点位模板落库（所有写库动作都经 DAO，界面不写 SQL）。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.project_dao = ProjectDAO(db)
        self.point_dao = SamplePointDAO(db)

    # ------------------------------------------------------------------
    # 预览 / 初始化
    # ------------------------------------------------------------------
    def preview(
        self,
        project_id: int,
        floor_plan: FloorPlan | Iterable[str],
        templates: TemplateSet | Sequence[PointTemplate] | None = None,
    ) -> tuple[int, int]:
        """返回 (待写入行数, 已存在行数)，用于界面上初始化前的提示。"""
        floors = self._floor_names(floor_plan)
        template_set = self._template_set(templates)
        rows = self._build_rows(project_id, floors, template_set)
        existing = self._existing_rows(project_id, floors, template_set)
        return len(rows), len(existing)

    def initialize(
        self,
        project_id: int,
        floor_plan: FloorPlan | Iterable[str],
        templates: TemplateSet | Sequence[PointTemplate] | None = None,
        *,
        skip_existing: bool = True,
    ) -> InitResult:
        """把选中楼层的点位批量写入 t_sample_point（可重复执行）。"""
        self._require_editable_project(project_id)
        floors = self._floor_names(floor_plan)
        if not floors:
            raise ValueError("请至少勾选一个楼层")
        template_set = self._template_set(templates)
        rows = self._build_rows(project_id, floors, template_set)
        existing = self._existing_rows(project_id, floors, template_set) if skip_existing else set()
        fresh = [row for row in rows if (row["floor"], row["point_name"]) not in existing]
        with self.db.transaction():
            inserted = self.point_dao.insert_many_ignore(fresh)
            if inserted:
                self.project_dao.touch(project_id)
        per_floor: dict[str, int] = {}
        for row in fresh:
            key = str(row["floor"])
            per_floor[key] = per_floor.get(key, 0) + 1
        # 实际写入行数可能少于 fresh（并发重复），按 DAO 返回值校正提示口径
        skipped = len(rows) - min(inserted, len(fresh))
        return InitResult(
            project_id=int(project_id),
            floors=tuple(floors),
            inserted=int(inserted),
            skipped=int(skipped),
            per_floor=per_floor,
        )


    # ------------------------------------------------------------------
    # 单点维护
    # ------------------------------------------------------------------
    def add_point(
        self,
        project_id: int,
        floor: str,
        point_name: str,
        point_type: str = "other",
        location_desc: str = "",
        remark: str = "",
    ) -> int:
        self._require_editable_project(project_id)
        name = str(point_name or "").strip()
        if not name:
            raise ValueError("点位名称不能为空")
        floor_name = Floor.parse(floor).name
        data = {
            "project_id": int(project_id),
            "floor": floor_name,
            "point_name": name,
            "point_type": ensure_member(POINT_TYPE, point_type or "other", "point_type"),
            "location_desc": str(location_desc or "").strip() or None,
            "remark": str(remark or "").strip() or None,
            "test_status": "pending",
        }
        with self.db.transaction():
            point_id = self.point_dao.insert(data)
            self.project_dao.touch(project_id)
        return point_id

    def rename_point(self, point_id: int, new_name: str) -> int:
        point = self._require_point(point_id)
        name = str(new_name or "").strip()
        if not name:
            raise ValueError("点位名称不能为空")
        if name == str(point["point_name"]):
            return 0
        with self.db.transaction():
            changed = self.point_dao.update(point_id, point_name=name)
            self.project_dao.touch(point["project_id"])
        return changed

    def update_point_type(self, point_id: int, point_type: str) -> int:
        self._require_point(point_id)
        return self.point_dao.update(
            point_id, point_type=ensure_member(POINT_TYPE, point_type, "point_type")
        )

    def delete_point(self, point_id: int) -> int:
        point = self._require_point(point_id)
        with self.db.transaction():
            deleted = self.point_dao.delete(point_id)
            self.project_dao.touch(point["project_id"])
        return deleted

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_points(self, project_id: int, floor: str | None = None):
        return self.point_dao.list_by_project(project_id, floor=floor)

    def floor_stats(self, project_id: int) -> list[dict[str, object]]:
        return [
            {"floor": str(row["floor"]), "total": int(row["total"]), "done": int(row["done"])}
            for row in self.point_dao.floor_stats(project_id)
        ]

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _floor_names(self, floor_plan: FloorPlan | Iterable[str]) -> list[str]:
        if isinstance(floor_plan, FloorPlan):
            floors = floor_plan.floors
        else:
            floors = [Floor.parse(name) for name in floor_plan]
        ordered = sorted(set(floors))
        return [floor.name for floor in ordered]

    @staticmethod
    def _template_set(
        templates: TemplateSet | Sequence[PointTemplate] | None,
    ) -> TemplateSet:
        if templates is None:
            return TemplateSet().validate()
        if isinstance(templates, TemplateSet):
            return templates.validate()
        return TemplateSet(templates=list(templates)).validate()

    def _build_rows(
        self, project_id: int, floors: Sequence[str], templates: TemplateSet
    ) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for floor in floors:
            rows.extend(templates.rows(project_id, floor))
        return rows

    def _existing_rows(
        self, project_id: int, floors: Sequence[str], templates: TemplateSet
    ) -> set[tuple[str, str]]:
        existing: set[tuple[str, str]] = set()
        for floor in floors:
            names = self.point_dao.existing_names(project_id, floor)
            for item in templates.templates:
                if item.name in names:
                    existing.add((floor, item.name))
        return existing

    def _require_editable_project(self, project_id: int):
        project = self.project_dao.get(project_id)
        if project is None:
            raise RecordNotFoundError(f"工程不存在：project_id={project_id}")
        if str(project["status"]) in ("completed", "archived"):
            raise ValueError("工程已完成或归档，不能再调整采样点（可在工程页重新开启测试）")
        return project

    def _require_point(self, point_id: int):
        point = self.point_dao.get(point_id)
        if point is None:
            raise RecordNotFoundError(f"采样点不存在：point_id={point_id}")
        return point

        return [floor.name for floor in self.floors]
