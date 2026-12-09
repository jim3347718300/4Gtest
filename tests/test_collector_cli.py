"""CLI 离线路径测试：参数解析 + parse 子命令（不接触真机）。"""

from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path

from collector.cli import build_parser, config_from_args, main
from tests.collector_fixtures import fixture_path


class CliParserTest(unittest.TestCase):
    def test_parse_subcommand_required(self) -> None:
        with self.assertRaises(SystemExit):
            build_parser().parse_args([])

    def test_collect_args(self) -> None:
        args = build_parser().parse_args(
            ["collect", "--point", "12", "--count", "5", "--interval", "500", "--append"]
        )
        self.assertEqual(args.command, "collect")
        self.assertEqual(args.point, 12)
        self.assertTrue(args.append)
        config = config_from_args(args)
        self.assertEqual(config.sample_count, 5)
        self.assertEqual(config.interval_ms, 500)

    def test_collect_needs_target(self) -> None:
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["collect", "--count", "5"])

    def test_point_and_project_mutually_exclusive(self) -> None:
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["collect", "--point", "1", "--project", "2"])


class CliParseCommandTest(unittest.TestCase):
    def test_parse_fixture_prints_summary(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main(["parse", "--file", str(fixture_path("registry_vivo_v2309a.txt"))])
        output = buffer.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("Phone Id 数：2", output)
        self.assertIn("主卡指标", output)
        self.assertIn("未采集字段", output)
        self.assertIn("pci", output)

    def test_parse_json(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main(
                ["parse", "--file", str(fixture_path("registry_lte_open.txt")), "--json"]
            )
        self.assertEqual(code, 0)
        self.assertIn("\"phones\"", buffer.getvalue())

    def test_parse_missing_file(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["parse", "--file", str(Path("no_such_file.txt"))])
        self.assertEqual(code, 1)
        self.assertIn("文件不存在", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
