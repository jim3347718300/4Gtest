"""一次 adb shell 跑多条命令，用唯一标记切分输出。

采样主路径只需一条 dumpsys，但 probe / info 要跑 getprop + 多条 dumpsys，
WiFi 下每次往返 100~200ms，合并成一个 shell 会话能省一半以上时间。
标记形如 `@@FG:<name>:BEGIN`，正常 dumpsys 文本里不会出现。
"""

from __future__ import annotations

from collections.abc import Mapping

from collector.adb_client import AdbClient

DEFAULT_PREFIX = "@@FG"


class CommandBatch:
    def __init__(self, prefix: str = DEFAULT_PREFIX) -> None:
        self.prefix = prefix

    def marker(self, name: str, edge: str) -> str:
        return f"{self.prefix}:{name}:{edge}"

    def build(self, commands: Mapping[str, str]) -> str:
        """把 {name: shell 命令} 拼成一条复合命令。"""
        parts: list[str] = []
        for name, command in commands.items():
            parts.append(f'echo "{self.marker(name, "BEGIN")}"')
            parts.append(command)
            parts.append(f'echo "{self.marker(name, "END")}"')
        return "; ".join(parts)

    def parse(self, text: str, names: list[str] | None = None) -> dict[str, str]:
        """按标记切分输出；标记缺失的段返回空串。"""
        results: dict[str, str] = {}
        current: str | None = None
        buffer: list[str] = []
        for line in (text or "").splitlines():
            stripped = line.strip()
            opened = self._match(stripped, "BEGIN")
            if opened:
                current = opened
                buffer = []
                continue
            closed = self._match(stripped, "END")
            if closed and current == closed:
                results[current] = "\n".join(buffer)
                current = None
                buffer = []
                continue
            if current is not None:
                buffer.append(line)
        for name in names or []:
            results.setdefault(name, "")
        return results

    def _match(self, line: str, edge: str) -> str | None:
        prefix = f"{self.prefix}:"
        suffix = f":{edge}"
        if line.startswith(prefix) and line.endswith(suffix):
            return line[len(prefix) : -len(suffix)]
        return None

    def run(
        self,
        client: AdbClient,
        commands: Mapping[str, str],
        *,
        timeout_s: float | None = None,
    ) -> dict[str, str]:
        """执行批量命令，返回 {name: 输出}；整体失败时抛 AdbCommandError。"""
        result = client.run(
            ["shell", self.build(commands)],
            timeout_s=timeout_s or client.command_timeout_s,
            check=True,
        )
        return self.parse(result.out, list(commands))


def run_commands(client: AdbClient, commands: Mapping[str, str], *, timeout_s: float | None = None) -> dict[str, str]:
    """便捷函数：默认前缀的批量执行。"""
    return CommandBatch().run(client, commands, timeout_s=timeout_s)
