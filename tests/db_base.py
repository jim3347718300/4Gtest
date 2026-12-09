"""测试基类：每个用例使用独立临时数据库文件，结束后关闭连接并清理。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db.dao.sample_point_dao import SamplePointDAO
from db.database import DatabaseManager
from db.models import Project, SamplePoint
from services.project_service import ProjectService


class DatabaseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self.db_path = Path(self._tmp_dir.name) / "survey_data.db"
        self.db = DatabaseManager(self.db_path).init()
        self.project_service = ProjectService(self.db)

    def tearDown(self) -> None:
        self.db.close_all()

    # ------------------------------------------------------------------
    # 便捷构造
    # ------------------------------------------------------------------
    def create_project(self, project_no: str = "P-001", **kwargs) -> int:
        data = {
            "project_no": project_no,
            "site_name": kwargs.pop("site_name", "测试站点"),
            "survey_time": kwargs.pop("survey_time", None),
        }
        data.update(kwargs)
        return self.project_service.create_project(Project(**data))

    def add_points(self, project_id: int, points: list) -> int:
        prepared = [SamplePoint(**p) if isinstance(p, dict) else p for p in points]
        return self.project_service.add_points(project_id, prepared)

    def add_point(self, project_id: int, floor: str, name: str, **kwargs) -> int:
        point = SamplePoint(floor=floor, point_name=name, **kwargs)
        self.project_service.add_points(project_id, [point])
        value = SamplePointDAO(self.db).max_value("point_id", "project_id = ?", (project_id,))
        return int(value)

    def point_status(self, point_id: int) -> str:
        return str(SamplePointDAO(self.db).get(point_id)["test_status"])
