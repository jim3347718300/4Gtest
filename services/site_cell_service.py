"""基站工参库与工参邻区关系服务（schema v5）。

页面只通过本服务读写 ``t_site_cell`` / ``t_cell_neighbor``：
    * 小区唯一标识 (project_id, pci, ci)，重复保存走 UPSERT；
    * 邻区按 (neighbor_pci, neighbor_earfcn) 去重，编辑时整组替换；
    * PCI / 经纬度 / 频点等校验集中在这里，界面不重复写规则。

English invariants:
    * A physical cell is identified by ``(project_id, pci, ci)``; edits never
      change that identity.
    * Neighbor rows are replaced as a complete group, which makes the UI save
      operation idempotent and avoids stale neighbors after re-import.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from db.dao.site_cell_dao import SiteCellDAO
from db.dao.trace_neighbor_dao import CellNeighborDAO
from db.database import DatabaseManager
from db.exceptions import RecordNotFoundError
from db.models import check_pci, now_text
from services.project_service import ProjectService


class SiteCellService:
    """基站工参 / 邻区关系的读写入口。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.project_service = ProjectService(db)
        self.site_dao = SiteCellDAO(db)
        self.neighbor_dao = CellNeighborDAO(db)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_cells(self, project_id: int, keyword: str = "") -> list[Any]:
        return self.site_dao.list_by_project(
            int(project_id), str(keyword or "").strip() or None
        )

    def get_cell(self, site_cell_id: int) -> Any | None:
        return self.site_dao.get(int(site_cell_id))

    def require_cell(self, site_cell_id: int) -> Any:
        row = self.site_dao.get(int(site_cell_id))
        if row is None:
            raise RecordNotFoundError(f"工参小区不存在：site_cell_id={site_cell_id}")
        return row

    def count_cells(self, project_id: int) -> int:
        return self.site_dao.count_by_project(int(project_id))

    def list_neighbors(self, site_cell_id: int) -> list[Any]:
        return self.neighbor_dao.list_by_cell(int(site_cell_id))

    # ------------------------------------------------------------------
    # 工参保存 / 删除
    # ------------------------------------------------------------------
    def save_cell(
        self,
        project_id: int,
        data: Mapping[str, Any],
        *,
        site_cell_id: int | None = None,
    ) -> int:
        """新增或更新一个小区，返回 site_cell_id。

        English: when ``site_cell_id`` is None this is an UPSERT on
        ``(project_id, pci, ci)``; callers must not try to create duplicates.
        """
        project = self.project_service.require_project(int(project_id))
        fields = self._cell_fields(data)
        if site_cell_id is None:
            with self.db.transaction():
                self.site_dao.upsert_cell(
                    {"project_id": int(project["project_id"]), **fields}
                )
            row = self.site_dao.get_by_identity(
                int(project["project_id"]), int(fields["pci"]), int(fields["ci"])
            )
            if row is None:  # pragma: no cover - UPSERT 成功后不应发生
                raise RecordNotFoundError("工参保存后未能读取到小区")
            return int(row["site_cell_id"])

        row = self.require_cell(site_cell_id)
        if int(row["project_id"]) != int(project["project_id"]):
            raise ValueError(
                f"工参小区 {site_cell_id} 属于工程 {row['project_id']}，"
                f"与当前工程 {project['project_id']} 不一致"
            )
        with self.db.transaction():
            self.site_dao.update(int(site_cell_id), **fields, update_time=now_text())
        return int(site_cell_id)

    def delete_cell(self, site_cell_id: int) -> int:
        self.require_cell(site_cell_id)
        return self.site_dao.delete(int(site_cell_id))
    # ------------------------------------------------------------------
    # 邻区整组替换
    # ------------------------------------------------------------------
    def replace_neighbors(
        self,
        site_cell_id: int,
        rows: Iterable[Mapping[str, Any]],
    ) -> int:
        """整组替换某小区的工参邻区；空列表表示清空。"""
        cell = self.require_cell(site_cell_id)
        prepared: list[dict[str, Any]] = []
        seen: set[tuple[int, int]] = set()
        for index, row in enumerate(rows, start=1):
            neighbor_pci = check_pci(row.get("neighbor_pci"), "neighbor_pci")
            if neighbor_pci is None:
                raise ValueError(f"第 {index} 条邻区缺少 PCI")
            earfcn = _required_int(row.get("neighbor_earfcn"), "neighbor_earfcn", minimum=0)
            key = (int(neighbor_pci), int(earfcn))
            if key in seen:
                raise ValueError(f"邻区重复：PCI={neighbor_pci} / EARFCN={earfcn}")
            seen.add(key)
            prepared.append(
                {
                    "site_cell_id": int(cell["site_cell_id"]),
                    "neighbor_pci": int(neighbor_pci),
                    "neighbor_ci": _optional_int(row.get("neighbor_ci"), "neighbor_ci", 0),
                    "neighbor_earfcn": int(earfcn),
                    "neighbor_band": _text_or_none(row.get("neighbor_band")),
                    "rsrp": _optional_float(row.get("rsrp"), "rsrp"),
                    "remark": _text_or_none(row.get("remark")),
                }
            )
        return self.neighbor_dao.replace_for_cell(int(site_cell_id), prepared)

    # ------------------------------------------------------------------
    # 字段清洗
    # ------------------------------------------------------------------
    @staticmethod
    def _cell_fields(data: Mapping[str, Any]) -> dict[str, Any]:
        pci = check_pci(data.get("pci"), "pci")
        if pci is None:
            raise ValueError("PCI 不能为空")
        ci = _required_int(data.get("ci"), "ci", minimum=0)
        latitude = _optional_float(data.get("latitude"), "latitude")
        longitude = _optional_float(data.get("longitude"), "longitude")
        if latitude is not None and not -90 <= latitude <= 90:
            raise ValueError(f"latitude 必须在 -90~90 之间：{latitude}")
        if longitude is not None and not -180 <= longitude <= 180:
            raise ValueError(f"longitude 必须在 -180~180 之间：{longitude}")
        bandwidth = _optional_float(data.get("bandwidth"), "bandwidth")
        if bandwidth is not None and bandwidth <= 0:
            raise ValueError(f"bandwidth 必须大于 0：{bandwidth}")
        return {
            "site_name": _text_or_none(data.get("site_name")) or "",
            "cell_name": _text_or_none(data.get("cell_name")) or "",
            "pci": int(pci),
            "ci": int(ci),
            "enb_id": _optional_int(data.get("enb_id"), "enb_id", 0),
            "tac": _optional_int(data.get("tac"), "tac", 0),
            "earfcn": _optional_int(data.get("earfcn"), "earfcn", 0),
            "band": _text_or_none(data.get("band")),
            "bandwidth": bandwidth,
            "longitude": longitude,
            "latitude": latitude,
            "address": _text_or_none(data.get("address")),
            "remark": _text_or_none(data.get("remark")),
        }


# ----------------------------------------------------------------------
# 工具
# ----------------------------------------------------------------------
def _text_or_none(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _required_int(value: Any, field_name: str, *, minimum: int | None = None) -> int:
    number = _optional_int(value, field_name, minimum)
    if number is None:
        raise ValueError(f"{field_name} 不能为空")
    return number


def _optional_int(value: Any, field_name: str, minimum: int | None = None) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是整数：{value!r}") from exc
    if minimum is not None and number < minimum:
        raise ValueError(f"{field_name} 不能小于 {minimum}：{number}")
    return number


def _optional_float(value: Any, field_name: str) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是数字：{value!r}") from exc

