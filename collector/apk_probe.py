"""辅助 APK 通道：检测 / 安装 / 触发 dump / 读回 JSON。

Android 13+ 的 dumpsys 拿不到 PCI/CI，因此配一个极小的 APK（见 `apk/` 目录）：
它只做一件事——调用 `TelephonyManager.getAllCellInfo()`，把服务小区/邻区的
PCI、CI、TAC、EARFCN、RSRP/RSRQ/SINR 写成 JSON 文件，由 adb 读回来。

为避免多一次 adb 往返，触发与读取放在同一条 shell 命令里：

    rm -f <file>
    am broadcast -n pkg/.DumpReceiver -a pkg.DUMP        # 首选：无界面
    [ -s <file> ] || am start -W -n pkg/.CellDumpActivity # 兜底：部分 ROM 拦广播
    cat <file>

`am broadcast` 会等 receiver 的 PendingResult.finish()（写盘完成）才返回，`-W` 会等
Activity 的 onCreate 执行完，所以 cat 一定拿到当次结果；`rm -f` 保证不会读到旧数据。
APK 不可用时返回明确的中文原因，采集器自动降级为纯 registry 口径（PCI/CI 留空，
绝不写 0）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from collector.adb_client import AdbClient
from collector.errors import AdbResult, CollectorError
from collector.parsers.cellinfo_json import CellDump, parse_cell_dump

APK_PACKAGE = "com.g4test.cellprobe"
APK_ACTIVITY = f"{APK_PACKAGE}/.CellDumpActivity"
APK_RECEIVER = f"{APK_PACKAGE}/.DumpReceiver"
APK_ACTION = f"{APK_PACKAGE}.DUMP"
APK_FILE = f"/sdcard/Android/data/{APK_PACKAGE}/files/cells.json"
# APK JSON 版本 2（APK 1.2.0 / versionCode 2）才开始带 gnss 节点；
# 1.0.0 只能上报小区：即使权限齐、定位开关打开，也拿不到经纬度/卫星。
GNSS_MIN_VERSION_CODE = 2
GNSS_MIN_VERSION = "1.2.0"
# 点位四周照片（相机 + 指南针 + SHA-256）从 1.4.0 / versionCode 4 开始提供；
# 老版本 APK 没有 PointPhotoActivity，自动测试勾选该功能会明确报「版本过低」。
PHOTO_MIN_VERSION_CODE = 4
PHOTO_MIN_VERSION = "1.4.0"
# 持续定位是手机端手动开启的前台服务；PC 只读状态，绝不代启停
SERVICE_STATE_COMMAND = f"dumpsys activity services {APK_PACKAGE}"
OVERLAY_APPOP = "SYSTEM_ALERT_WINDOW"

_BROADCAST = f"am broadcast -n {APK_RECEIVER} -a {APK_ACTION} >/dev/null 2>&1"
_START_ACTIVITY = f"am start -W -n {APK_ACTIVITY} >/dev/null 2>&1"
# 末尾 `|| true`：APK 未安装时 cat 会 exit=1，不应把“没装 APK”误报成 adb 失败
DUMP_COMMAND = (
    f"{_BROADCAST}; if [ ! -s {APK_FILE} ]; then {_START_ACTIVITY}; fi; "
    f"cat {APK_FILE} 2>/dev/null || true"
)
RESET_DUMP_COMMAND = f"rm -f {APK_FILE}; {DUMP_COMMAND}"
# 前台通道：广播在 Android 10+ 属于后台，定位只能拿到缓存值；
# 需要新坐标/卫星时用 Activity（Theme.NoDisplay，不闪屏）同步跑一次。
FOREGROUND_DUMP_COMMAND = f"rm -f {APK_FILE}; {_START_ACTIVITY}; cat {APK_FILE} 2>/dev/null || true"


REQUIRED_PERMISSIONS: tuple[str, ...] = (
    "android.permission.ACCESS_FINE_LOCATION",
    "android.permission.ACCESS_COARSE_LOCATION",
    "android.permission.READ_PHONE_STATE",
    # 1.4.0 起四周照片需要相机；安装时一并授权，避免现场弹窗卡住自动测试。
    # 老版本 APK 未声明该权限，grant 会失败但不影响既有采集能力。
    "android.permission.CAMERA",
)

_PERMISSION_PATTERN = r"{name}:\s*granted=(true|false)"
_VERSION_NAME = re.compile(r"versionName=(\S+)")
_VERSION_CODE = re.compile(r"versionCode=(\d+)")
_LOCATION_MODE = re.compile(r"^\s*(\d+)\s*$")
_APPOP_MODE = re.compile(
    rf"{OVERLAY_APPOP}:\s*(allow|deny|default)\b", re.IGNORECASE
)


@dataclass
class ApkStatus:
    """辅助 APK 的可用状态（给 CLI / 界面 / raw_json.meta 用）。

    English: feature gates are version-code based. Keep ``supports_*`` in sync
    with the APK manifest/versionCode when a new capture feature is added.
    """

    installed: bool = False
    ready: bool = False
    version: str | None = None
    version_code: int | None = None
    path: str | None = None
    permissions: dict[str, bool] = field(default_factory=dict)
    location_mode: int | None = None
    reason: str = ""
    package: str = APK_PACKAGE
    live_running: bool = False
    overlay_allowed: bool | None = None

    @property
    def location_enabled(self) -> bool | None:
        return None if self.location_mode is None else self.location_mode != 0

    @property
    def missing_permissions(self) -> list[str]:
        return [name for name, granted in self.permissions.items() if not granted]

    @property
    def supports_gnss(self) -> bool:
        """是否具备 GNSS 采集能力（1.2.0 / versionCode 2 起才有 gnss 节点）。"""
        return self.version_code is not None and self.version_code >= GNSS_MIN_VERSION_CODE

    @property
    def supports_photo(self) -> bool:
        """是否具备四周照片能力（1.4.0 / versionCode 4 起才有 PointPhotoActivity）。"""
        return self.version_code is not None and self.version_code >= PHOTO_MIN_VERSION_CODE

    def as_dict(self) -> dict[str, object]:
        return {
            "package": self.package,
            "installed": self.installed,
            "ready": self.ready,
            "version": self.version,
            "supports_gnss": self.supports_gnss,
            "supports_photo": self.supports_photo,
            "location_enabled": self.location_enabled,
            "permissions": dict(self.permissions),
            "reason": self.reason,
            "live_running": self.live_running,
            "overlay_allowed": self.overlay_allowed,
        }

    def describe(self) -> str:
        if not self.installed:
            return "辅助 APK 未安装（PCI/CI 将留空）：python -m collector.cli apk --install <apk路径>"
        if not self.ready:
            return f"辅助 APK 已安装但不可用：{self.reason}"
        live = (
            "；手机端持续定位运行中"
            if self.live_running
            else "；手机端持续定位未开启（请在手机「4G探针」点开始）"
        )
        text = f"辅助 APK 就绪（v{self.version or '?'}，pkg={self.package}）{live}"
        if not self.supports_gnss:
            text += (
                f"；但该版本只上报小区、不采集经纬度/卫星，请升级到 {GNSS_MIN_VERSION}+"
                f"（推荐 {PHOTO_MIN_VERSION}）"
            )
        if not self.supports_photo:
            text += f"；该版本无四周照片功能，勾选拍照需升级到 {PHOTO_MIN_VERSION}+"
        return text


class ApkProbe:
    """对一个 adb 设备操作辅助 APK。"""

    def __init__(
        self,
        client: AdbClient,
        *,
        timeout_s: float | None = None,
        package: str = APK_PACKAGE,
    ) -> None:
        self.client = client
        self.package = package
        self.timeout_s = float(timeout_s if timeout_s is not None else max(10.0, client.shell_timeout_s))
        self._status: ApkStatus | None = None

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def status(self, refresh: bool = False) -> ApkStatus:
        if self._status is not None and not refresh:
            return self._status
        status = ApkStatus(package=self.package)
        path_result = self.client.shell(f"pm path {self.package}", timeout_s=self.timeout_s, retry=0)
        status.path = _first_package_path(path_result.out)
        status.installed = status.path is not None
        if not status.installed:
            status.reason = "未安装"
            self._status = status
            return status

        package_result = self.client.shell(
            f"dumpsys package {self.package}", timeout_s=self.timeout_s, retry=0
        )
        text = package_result.out
        version = _VERSION_NAME.search(text)
        code = _VERSION_CODE.search(text)
        status.version = version.group(1) if version else None
        status.version_code = int(code.group(1)) if code else None
        for permission in REQUIRED_PERMISSIONS:
            pattern = _PERMISSION_PATTERN.format(name=re.escape(permission))
            matches = re.findall(pattern, text)
            status.permissions[permission] = bool(matches) and matches[-1] == "true"

        mode_result = self.client.shell(
            "settings get secure location_mode", timeout_s=self.timeout_s, retry=0
        )
        match = _LOCATION_MODE.match(mode_result.out)
        status.location_mode = int(match.group(1)) if match else None

        # 只读：前台服务是否在跑 + 悬浮窗是否已授权（不执行 appops set / am startservice）
        service_result = self.client.shell(
            SERVICE_STATE_COMMAND, timeout_s=self.timeout_s, retry=0
        )
        status.live_running = bool(
            service_result.ok and _service_running(service_result.out, self.package)
        )
        overlay_result = self.client.shell(
            f"appops get {self.package} {OVERLAY_APPOP}",
            timeout_s=self.timeout_s,
            retry=0,
        )
        status.overlay_allowed = _appop_allowed(overlay_result.out)

        if not status.permissions.get("android.permission.ACCESS_FINE_LOCATION", False):
            status.reason = "未授权定位权限（ACCESS_FINE_LOCATION）"
        elif status.location_mode == 0:
            status.reason = "手机定位服务已关闭"
        elif status.location_mode is None:
            status.reason = "无法读取定位开关状态"
        else:
            status.ready = True
        self._status = status
        return status

    def live_running(self) -> bool:
        """只读查询前台持续定位服务是否在运行（不负责启动/停止）。"""
        result = self.client.shell(
            SERVICE_STATE_COMMAND, timeout_s=self.timeout_s, retry=0
        )
        return bool(result.ok and _service_running(result.out, self.package))

    # ------------------------------------------------------------------
    # 安装 / 授权
    # ------------------------------------------------------------------
    def install(self, apk_path: str | Path, *, grant: bool = True) -> str:
        path = Path(apk_path)
        if not path.is_file():
            raise CollectorError(f"APK 文件不存在：{path}")
        timeout_s = max(120.0, self.client.command_timeout_s)
        result = self.client.run(
            ["install", "-r", "-g", str(path)],
            timeout_s=timeout_s,
            retry=0,
        )
        message = (result.err or result.out).strip() or f"exit={result.code}"
        if not _install_succeeded(result) and _should_retry_without_grant(message):
            # vivo / 部分 ROM 会拒绝 `-g` 批量授权（INSTALL_FAILED_ABORTED），
            # 改成普通安装再逐条 pm grant，兼容性更好。
            fallback = self.client.run(
                ["install", "-r", str(path)],
                timeout_s=timeout_s,
                retry=0,
            )
            if _install_succeeded(fallback):
                result = fallback
            else:
                fallback_message = (fallback.err or fallback.out).strip() or f"exit={fallback.code}"
                message = f"{message}；去掉 -g 重试仍失败：{fallback_message}"
        if not _install_succeeded(result):
            hint = _install_failure_hint(message)
            detail = f"{hint}（原始信息：{message}）" if hint else message
            raise CollectorError(f"安装辅助 APK 失败：{detail}")
        if grant:
            self.grant()
        self._status = None
        return result.out.strip()

    def grant(self) -> dict[str, bool]:
        """逐条授予运行时权限（部分 ROM 需要显式 pm grant）。"""
        result: dict[str, bool] = {}
        for permission in REQUIRED_PERMISSIONS:
            outcome = self.client.shell(f"pm grant {self.package} {permission}", retry=0)
            result[permission] = outcome.ok and not outcome.err.strip()
        self._status = None
        return result

    def uninstall(self) -> str:
        result = self.client.run(["uninstall", self.package], timeout_s=self.timeout_s, retry=0)
        self._status = None
        return (result.out or result.err).strip()

    # ------------------------------------------------------------------
    # 采样
    # ------------------------------------------------------------------
    def read_raw(self, *, foreground: bool = False) -> AdbResult:
        """触发一次 APK dump 并读回 JSON 文本。

        ``foreground=True`` 走 Activity 通道：Android 10+ 广播属于后台，
        定位/卫星只能拿到缓存值，需要新坐标时用前台通道（不闪屏）。
        """
        command = FOREGROUND_DUMP_COMMAND if foreground else RESET_DUMP_COMMAND
        return self.client.shell(command, timeout_s=self.timeout_s, retry=0)

    def read_dump(
        self,
        captured_at: datetime | None = None,
        *,
        foreground: bool = False,
    ) -> tuple[CellDump | None, str | None]:
        """返回 (解析结果, 错误原因)；错误原因可直接展示给用户。"""
        result = self.read_raw(foreground=foreground)
        if not result.ok:
            return None, result.first_error_line or f"读取辅助 APK 失败（exit={result.code}）"
        dump = parse_cell_dump(result.out, captured_at or datetime.now())
        if dump is None:
            return None, "辅助 APK 无输出（未安装、广播被拦截且 Activity 也未启动）"
        if not dump.ok:
            return dump, dump.error or "辅助 APK 返回失败"
        return dump, None

    def dump_to_file(self, target: str | Path) -> Path:
        result = self.read_raw()
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(result.out or "", encoding="utf-8")
        return path


def _first_package_path(text: str) -> str | None:
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("package:"):
            return line[len("package:") :].strip()
    return None


def _service_running(text: str, package: str = APK_PACKAGE) -> bool:
    """解析 ``dumpsys activity services``：必须出现本包 ProbeService 且处于前台。"""
    content = text or ""
    if "ProbeService" not in content or package not in content:
        return False
    # 不同 ROM 字段略有差异；有明确的 foregroundServiceType 也可视为前台
    return "isForeground=true" in content or "foregroundServiceType=location" in content


def _appop_allowed(text: str) -> bool | None:
    """解析 ``appops get <pkg> SYSTEM_ALERT_WINDOW``；读不到返回 None。"""
    match = _APPOP_MODE.search(text or "")
    if match is None:
        return None
    return match.group(1).lower() == "allow"


def _install_succeeded(result: AdbResult) -> bool:
    return bool(result.ok and "Success" in result.out)


def _should_retry_without_grant(message: str) -> bool:
    text = message.lower()
    return "user rejected permissions" in text or "install_failed_aborted" in text


def _install_failure_hint(message: str) -> str:
    """把 adb 安装失败码翻成现场可执行的提示（原始信息仍保留）。"""
    text = message.lower()
    if "user rejected permissions" in text or "install_failed_aborted" in text:
        return (
            "手机端未确认安装：请解锁并保持亮屏，在安装弹窗中点「允许/继续安装」；"
            "vivo/OPPO 还需在开发者选项里开启「USB 安装」"
        )
    if "install_failed_user_restricted" in text:
        return "手机限制了 USB 安装：请开启开发者选项中的「USB 安装」后重试"
    if "install_failed_update_incompatible" in text:
        return "与手机里已安装的版本签名不一致：请先卸载旧版「4G探针」再重试"
    if "install_failed_version_downgrade" in text:
        return "手机里已安装更高版本：请先卸载后再安装"
    if "insufficient_storage" in text or "no space" in text:
        return "手机存储空间不足：请清理后重试"
    return ""


def find_local_apk(root: str | Path | None = None) -> Path | None:
    """在 apk/ 目录里找最新的 .apk（`apk --install` 不带路径时用）。"""
    from collector.config import LOCAL_APK_DIR

    base = Path(root) if root is not None else LOCAL_APK_DIR
    if not base.is_dir():
        return None
    candidates = [path for path in base.rglob("*.apk") if path.is_file()]
    if not candidates:
        return None
    candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return candidates[0]

