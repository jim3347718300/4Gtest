"""现场排障用：把手机上的原始报文原样落盘（不改一个字）。

标定解析正则、复核"为什么这个点没数据"都靠这份原始文本；
保存的文本与程序解析用的是同一份 dumpsys 输出，可离线重放。
"""

from __future__ import annotations

from pathlib import Path

from collector.adb_client import AdbClient
from collector.command_batch import CommandBatch
from collector.device import DeviceInspector

PROBE_COMMANDS: dict[str, str] = {
    "telephony.registry": "dumpsys telephony.registry",
    "phone": "dumpsys phone",
    "connectivity": "dumpsys connectivity",
    "battery": "dumpsys battery",
    "getprop": "getprop",
}


def probe(client: AdbClient, out_dir: str | Path, *, timeout_s: float = 60.0) -> dict[str, Path]:
    """执行一批 dumpsys 并写入 out_dir，返回 {名称: 路径}。"""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    serial = client.require_device()
    info = DeviceInspector(client).info(serial)
    outputs = CommandBatch().run(client, PROBE_COMMANDS, timeout_s=timeout_s)
    saved: dict[str, Path] = {}
    for name, text in outputs.items():
        path = target_dir / f"{name.replace('.', '_')}.txt"
        path.write_text(text, encoding="utf-8", errors="replace")
        saved[name] = path
    (target_dir / "device.txt").write_text(
        "\n".join(f"{key}={value}" for key, value in info.as_dict().items()), encoding="utf-8"
    )
    return saved
