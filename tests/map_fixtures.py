"""地图相关测试的共用构造：在内存里生成合法 PNG，不依赖 Qt / Pillow。

服务层只解析文件头，所以这里只需要一个结构正确的 PNG（IHDR + IDAT + IEND），
像素内容用纯色填充，够用且生成速度稳定。
"""

from __future__ import annotations

import struct
import zlib

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def make_png(
    width: int = 4,
    height: int = 3,
    color: tuple[int, int, int] = (255, 255, 255),
) -> bytes:
    """生成一张 ``width × height`` 的纯色 RGB PNG。"""
    if width <= 0 or height <= 0:
        raise ValueError("PNG 宽高必须为正数")
    row = b"\x00" + bytes(color) * int(width)
    raw = row * int(height)
    ihdr = struct.pack(">IIBBBBB", int(width), int(height), 8, 2, 0, 0, 0)
    return (
        PNG_MAGIC
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 9))
        + _chunk(b"IEND", b"")
    )
