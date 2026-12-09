"""执行前自检：把「adbd / 设备 / 拨测号 / 通话状态 / 点位」一次检查完。

只是只读检查，不写数据库；返回结果给界面展示。
自检不通过时界面可让操作员明确选择「仍然开始」，避免长测跑到一半才发现号码为空。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_CALL_NUMBER_RE = re.compile(r"^[0-9+*#]{3,32}$")
_PING_HOST_RE = re.compile(r"^[A-Za-z0-9_.:\-]+$")


@dataclass(frozen=True)
class PreflightItem:
    """一项检查；blocking=True 表示失败后不应直接开测。"""

    key: str
    label: str
    ok: bool
    detail: str
    blocking: bool = True


@dataclass(frozen=True)
class PreflightReport:
    items: tuple[PreflightItem, ...] = ()
    serial: str = ""
    call_state: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def blocking_issues(self) -> tuple[PreflightItem, ...]:
        return tuple(item for item in self.items if item.blocking and not item.ok)

    @property
    def warnings(self) -> tuple[PreflightItem, ...]:
        return tuple(item for item in self.items if not item.blocking and not item.ok)

    @property
    def ok(self) -> bool:
        return not self.blocking_issues

    def summary(self) -> str:
        if self.ok and not self.warnings:
            return "自检通过，可以开始测试"
        parts: list[str] = []
        if self.blocking_issues:
            parts.append("阻塞：" + "；".join(f"{item.label}（{item.detail}）" for item in self.blocking_issues))
        if self.warnings:
            parts.append("提醒：" + "；".join(f"{item.label}（{item.detail}）" for item in self.warnings))
        return " | ".join(parts)

    def as_text(self) -> str:
        lines = [f"执行前自检：{'通过' if self.ok else '未通过'}"]
        if self.serial:
            lines.append(f"目标设备：{self.serial}")
        for item in self.items:
            mark = "✓" if item.ok else ("✗" if item.blocking else "!")
            lines.append(f"{mark} {item.label}：{item.detail}")
        return "\n".join(lines)


def _item(key: str, label: str, ok: bool, detail: str, *, blocking: bool = True) -> PreflightItem:
    return PreflightItem(key, label, ok, detail, blocking)


def run_preflight(
    service: Any,
    *,
    point_count: int,
    call_number: str,
    voice_loops: int,
    ping_host: str = "",
    serial: str | None = None,
    capture_photos: bool = False,
) -> PreflightReport:
    """执行一次只读自检；不抛异常，所有问题都体现在 items 中。"""
    items: list[PreflightItem] = []
    detected_serial = ""
    call_state: int | None = None

    if service is None:
        items.append(_item("service", "执行服务", False, "不可用：请确认 adb 已安装并连接手机"))
        return PreflightReport(items=tuple(items))

    collect = getattr(service, "collect_service", None)
    if collect is None:
        items.append(_item("collect", "采集通道", False, "不可用：adb 未安装或采集服务初始化失败"))
    else:
        client = getattr(collect, "client", None)
        if client is None:
            items.append(_item("adb", "ADB 客户端", False, "采集服务缺少 adb 客户端"))
        else:
            try:
                version = str(client.version() or "").strip()
                items.append(_item("adb", "ADB 版本", True, version or "已响应"))
            except Exception as exc:  # noqa: BLE001 - 自检必须汇总所有问题
                items.append(_item("adb", "ADB 版本", False, f"adb 不可用：{exc}"))

            target_client = (
                client.with_serial(str(serial).strip()) if str(serial or "").strip() else client
            )
            try:
                detected_serial = str(target_client.require_device())
                items.append(_item("device", "设备在线", True, detected_serial))
            except Exception as exc:  # noqa: BLE001
                items.append(_item("device", "设备在线", False, str(exc)))

    number = str(call_number or "").strip()
    if not number:
        items.append(_item("number", "拨测号码", False, "未填写，语音拨测会失败"))
    elif not _CALL_NUMBER_RE.match(number):
        items.append(_item("number", "拨测号码", False, "仅支持数字、+、*、#，长度 3~32"))
    else:
        items.append(_item("number", "拨测号码", True, number))

    host = str(ping_host or "").strip()
    if not host:
        items.append(_item("ping_host", "Ping 目标", False, "未填写 Ping 目标", blocking=False))
    elif not _PING_HOST_RE.match(host):
        items.append(_item("ping_host", "Ping 目标", False, "包含非法字符", blocking=False))
    else:
        items.append(_item("ping_host", "Ping 目标", True, host, blocking=False))

    if int(voice_loops) <= 0:
        items.append(_item("loops", "拨测次数", False, "拨测次数必须大于 0"))
    else:
        items.append(_item("loops", "拨测次数", True, f"{int(voice_loops)} 次", blocking=False))

    if int(point_count) <= 0:
        items.append(_item("points", "待测点位", False, "当前范围没有点位"))
    else:
        items.append(_item("points", "待测点位", True, f"{int(point_count)} 个", blocking=False))

    dialer = getattr(service, "voice_dialer", None)
    if dialer is None or not hasattr(dialer, "dial") or not hasattr(dialer, "call_state"):
        items.append(_item("voice", "语音拨测通道", False, "不可用：请连接手机并确认 adb 可用"))
    else:
        try:
            call_state = dialer.call_state()
        except Exception as exc:  # noqa: BLE001
            items.append(_item("call_state", "通话状态", False, f"读取失败：{exc}", blocking=False))
        else:
            if call_state is None:
                items.append(_item("call_state", "通话状态", False, "无法读取（不影响其它步骤）", blocking=False))
            elif int(call_state) != 0:
                items.append(
                    _item("call_state", "通话状态", False, f"当前状态={call_state}，请先挂断电话")
                )
            else:
                items.append(_item("call_state", "通话状态", True, "空闲", blocking=False))

    if capture_photos:
        # 四周照片是可选步骤：失败只提醒，不阻塞（现场可以先测射频，稍后补拍）
        photo = getattr(service, "photo_capture", None)
        if photo is None or not hasattr(photo, "ready"):
            items.append(_item("photos", "四周照片", False, "不可用：拍照通道未初始化", blocking=False))
        else:
            try:
                ready, detail = photo.ready()
            except Exception as exc:  # noqa: BLE001
                items.append(_item("photos", "四周照片", False, f"检查失败：{exc}", blocking=False))
            else:
                items.append(_item("photos", "四周照片", bool(ready), detail, blocking=False))

    return PreflightReport(
        items=tuple(items),
        serial=detected_serial or str(serial or ""),
        call_state=call_state,
    )
