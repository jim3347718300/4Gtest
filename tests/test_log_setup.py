"""日志初始化测试：目录解析、关闭开关、UTF-8 落盘与滚动。"""

from __future__ import annotations

import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from collector import cli
from collector.log_setup import file_logging_disabled, resolve_log_dir, setup_logging


def _reset_root_logging() -> None:
    """关闭并移除根日志处理器，释放文件句柄（否则临时目录删不掉）。"""
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # pragma: no cover - 关闭失败不影响后续断言
            pass
    root.setLevel(logging.WARNING)


class LogSetupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)  # LIFO：先重置日志，再删临时目录
        self.addCleanup(_reset_root_logging)
        self.log_dir = Path(self._tmp.name) / "logs"

    def test_env_dir_override(self) -> None:
        with mock.patch.dict(os.environ, {"FG_LOG_DIR": str(self.log_dir)}):
            self.assertEqual(resolve_log_dir(Path("fallback")), self.log_dir)
        self.assertEqual(resolve_log_dir(Path("fallback")), Path("fallback"))

    def test_file_logging_switch(self) -> None:
        with mock.patch.dict(os.environ, {"FG_NO_FILE_LOG": "1"}):
            self.assertTrue(file_logging_disabled())
            self.assertIsNone(setup_logging(log_dir=self.log_dir))
            self.assertFalse(self.log_dir.exists(), "关闭文件日志时不应创建日志目录")
        with mock.patch.dict(os.environ, {"FG_NO_FILE_LOG": "0"}):
            self.assertFalse(file_logging_disabled())

    def test_utf8_and_rotation(self) -> None:
        with mock.patch.dict(os.environ, {"FG_NO_FILE_LOG": "0"}):
            log_file = setup_logging(
                log_dir=self.log_dir,
                filename="run.log",
                max_bytes=512,
                backup_count=2,
            )
        self.assertEqual(log_file, self.log_dir / "run.log")
        assert log_file is not None
        logger = logging.getLogger("tests.log_setup")
        for index in range(40):
            logger.info("第 %d 行：中文日志需要按 UTF-8 落盘", index)
        _reset_root_logging()

        self.assertTrue(log_file.exists())
        self.assertTrue((self.log_dir / "run.log.1").exists(), "超过 max_bytes 应该滚动")
        self.assertIn("中文日志需要按 UTF-8 落盘", log_file.read_text(encoding="utf-8"))
        backups = sorted(path.name for path in self.log_dir.glob("run.log.*"))
        self.assertLessEqual(len(backups), 2, f"backup_count=2 时最多两个历史文件：{backups}")

    def test_cli_wrapper_uses_env_dir(self) -> None:
        with mock.patch.dict(os.environ, {"FG_NO_FILE_LOG": "0", "FG_LOG_DIR": str(self.log_dir)}):
            log_file = cli.setup_logging(False, Path("ignored"))
        self.assertEqual(log_file, self.log_dir / "collector.log")
        logging.getLogger("tests.log_setup").warning("CLI 日志包装器")
        _reset_root_logging()
        assert log_file is not None
        self.assertIn("CLI 日志包装器", log_file.read_text(encoding="utf-8"))

    def test_unwritable_dir_falls_back_to_console(self) -> None:
        blocked = Path(self._tmp.name) / "occupied"
        blocked.mkdir()
        with mock.patch.dict(os.environ, {"FG_NO_FILE_LOG": "0"}):
            with mock.patch("collector.log_setup.RotatingFileHandler", side_effect=OSError("只读")):
                self.assertIsNone(setup_logging(log_dir=blocked))
        self.assertTrue(logging.getLogger().handlers, "文件日志不可用时仍要保留控制台输出")


if __name__ == "__main__":
    unittest.main()
