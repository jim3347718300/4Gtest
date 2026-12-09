"""运行路径解析测试：源码模式与 PyInstaller 冻结模式。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

import app_paths
from db.database import DB_FILENAME, default_db_path, schema_path


class AppPathsTest(unittest.TestCase):
    def test_source_mode_uses_project_root(self):
        root = Path(app_paths.__file__).resolve().parent
        self.assertFalse(app_paths.is_frozen())
        self.assertEqual(app_paths.project_root(), root)
        self.assertEqual(app_paths.data_dir(), root)
        self.assertEqual(app_paths.resource_dir(), root)
        self.assertEqual(app_paths.resource_path("db", "schema.sql"), root / "db" / "schema.sql")

    def test_frozen_mode_uses_exe_dir_and_meipass(self):
        with self.subTest("onedir"):
            with self._frozen_context() as (tmp, internal):
                self.assertTrue(app_paths.is_frozen())
                self.assertEqual(app_paths.data_dir(), tmp)
                self.assertEqual(app_paths.resource_dir(), internal)
                self.assertEqual(
                    app_paths.resource_path("db", "schema.sql"), internal / "db" / "schema.sql"
                )

    def test_frozen_mode_without_meipass_falls_back_to_exe_dir(self):
        with self._frozen_context(with_meipass=False) as (tmp, _):
            self.assertEqual(app_paths.data_dir(), tmp)
            self.assertEqual(app_paths.resource_dir(), tmp)

    def test_schema_path_source_exists(self):
        self.assertTrue(schema_path().is_file())
        self.assertEqual(schema_path().name, "schema.sql")

    def test_schema_path_uses_resource_dir_when_frozen(self):
        with self._frozen_context() as (_, internal):
            self.assertEqual(schema_path(), internal / "db" / "schema.sql")

    def test_default_db_path_uses_data_dir_when_frozen(self):
        with self._frozen_context() as (tmp, _):
            self.assertEqual(default_db_path(), tmp / DB_FILENAME)

    @staticmethod
    def _frozen_context(*, with_meipass: bool = True):
        class _Context:
            def __enter__(self):
                import tempfile

                self._tmp = tempfile.TemporaryDirectory()
                root = Path(self._tmp.name)
                internal = root / "_internal"
                self._patches = [
                    mock.patch.object(app_paths, "is_frozen", return_value=True),
                    mock.patch.object(sys, "executable", str(root / "4Gtest.exe")),
                ]
                if with_meipass:
                    self._patches.append(
                        mock.patch.object(sys, "_MEIPASS", str(internal), create=True)
                    )
                for patch in self._patches:
                    patch.start()
                return root, internal

            def __exit__(self, exc_type, exc, tb):
                for patch in reversed(self._patches):
                    patch.stop()
                self._tmp.cleanup()
                return False

        return _Context()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
