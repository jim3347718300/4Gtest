"""辅助 APK 通道测试：状态判定 / 权限识别 / 单次 dump 命令 / 降级行为。

真机（vivo V2309A / Android 16）暴露过两个坑，这里都固化成用例：

1. `dumpsys package` 里权限行是 `android.permission.ACCESS_FINE_LOCATION: granted=true`，
   权限名本身已含 `android.permission.` 前缀，正则不能重复拼接（否则永远判成未授权）；
2. APK 未安装时 `cat` 会返回 exit=1，命令末尾必须 `|| true`，否则会被误报成 adb 故障，
   而不是“没装 APK → 降级为纯 dumpsys”。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from collector.apk_probe import (
    APK_FILE,
    APK_PACKAGE,
    DUMP_COMMAND,
    FOREGROUND_DUMP_COMMAND,
    REQUIRED_PERMISSIONS,
    RESET_DUMP_COMMAND,
    ApkProbe,
    find_local_apk,
)
from collector.errors import AdbResult, CollectorError
from tests.collector_fixtures import load_fixture

# 真机 `dumpsys package com.g4test.cellprobe` 的权限片段（已裁剪）
PACKAGE_TEXT = """\
Packages:
  Package [com.g4test.cellprobe] (5b1c3d1):
    versionCode=1 minSdk=26 targetSdk=34
    versionName=1.0.0
    requested permissions:
      android.permission.ACCESS_FINE_LOCATION
      android.permission.ACCESS_COARSE_LOCATION
      android.permission.READ_PHONE_STATE
      android.permission.CAMERA
    install permissions:
      android.permission.ACCESS_FINE_LOCATION: granted=true, flags=[ USER_SENSITIVE_WHEN_GRANTED|USER_SENSITIVE_WHEN_DENIED]
      android.permission.ACCESS_COARSE_LOCATION: granted=true, flags=[ USER_SENSITIVE_WHEN_GRANTED|USER_SENSITIVE_WHEN_DENIED]
      android.permission.READ_PHONE_STATE: granted=true, flags=[ USER_SENSITIVE_WHEN_GRANTED|USER_SENSITIVE_WHEN_DENIED]
      android.permission.CAMERA: granted=true, flags=[ USER_SENSITIVE_WHEN_GRANTED|USER_SENSITIVE_WHEN_DENIED]
    runtime permissions:
      android.permission.ACCESS_FINE_LOCATION: granted=true
      android.permission.ACCESS_COARSE_LOCATION: granted=true
      android.permission.READ_PHONE_STATE: granted=true
      android.permission.CAMERA: granted=true
"""


def _package_text(
    permissions: dict[str, bool],
    *,
    version_code: int = 1,
    version_name: str = "1.0.0",
) -> str:
    head = PACKAGE_TEXT.split("    runtime permissions:")[0].rstrip("\n")
    head = head.replace(
        "versionCode=1 minSdk=26 targetSdk=34",
        f"versionCode={version_code} minSdk=26 targetSdk=34",
    ).replace("versionName=1.0.0", f"versionName={version_name}")
    lines = [head, "    runtime permissions:"]
    for name, granted in permissions.items():
        lines.append(f"      {name}: granted={'true' if granted else 'false'}")
    return "\n".join(lines) + "\n"


SERVICE_RUNNING_TEXT = """\
ACTIVITY MANAGER SERVICES (dumpsys activity services)
  User 0:
  ServiceRecord{5b1c3d1 u0 com.g4test.cellprobe/.ProbeService}
    intent={cmp=com.g4test.cellprobe/.ProbeService}
    packageName=com.g4test.cellprobe
    isForeground=true foregroundId=4101 foregroundServiceType=0x8
"""

SERVICE_STOPPED_TEXT = """\
ACTIVITY MANAGER SERVICES (dumpsys activity services)
  User 0:
"""

OVERLAY_ALLOWED_TEXT = "SYSTEM_ALERT_WINDOW: allow; time=+1h2m3s ago\n"
OVERLAY_DEFAULT_TEXT = "SYSTEM_ALERT_WINDOW: default; time=-1h2m3s\n"



class FakeApkClient:
    """替身 AdbClient：只实现 ApkProbe 用到的那几个入口。"""

    def __init__(
        self,
        *,
        installed: bool = True,
        permissions: dict[str, bool] | None = None,
        location_mode: str = "3",
        dump_out: str = "",
        dump_ok: bool = True,
        dump_err: str = "",
        install_reject_grant: bool = False,
        install_ok: bool = True,
        install_error: str = "",
        service_out: str = "",
        overlay_out: str = "",
        version_code: int = 1,
        version_name: str = "1.0.0",
    ) -> None:
        self.installed = installed
        self.permissions = dict(permissions or {name: True for name in REQUIRED_PERMISSIONS})
        self.location_mode = location_mode
        self.dump_out = dump_out
        self.dump_ok = dump_ok
        self.dump_err = dump_err
        self.install_reject_grant = install_reject_grant
        self.install_ok = install_ok
        self.install_error = install_error
        self.service_out = service_out
        self.overlay_out = overlay_out
        self.version_code = version_code
        self.version_name = version_name
        self.shell_timeout_s = 15.0
        self.command_timeout_s = 30.0
        self.calls: list[str] = []

    def shell(self, command: str, timeout_s: float | None = None, retry: int | None = None) -> AdbResult:
        self.calls.append(command)
        if command.startswith("pm path"):
            out = f"package:/data/app/~~abc==/{APK_PACKAGE}-xyz==/base.apk\n" if self.installed else ""
            return AdbResult(command=command, ok=True, code=0, out=out)
        if command.startswith(f"dumpsys package {APK_PACKAGE}"):
            return AdbResult(
                command=command,
                ok=True,
                code=0,
                out=_package_text(
                    self.permissions,
                    version_code=self.version_code,
                    version_name=self.version_name,
                ),
            )
        if command.startswith("settings get secure location_mode"):
            return AdbResult(command=command, ok=True, code=0, out=self.location_mode + "\n")
        if command.startswith("dumpsys activity services"):
            return AdbResult(command=command, ok=True, code=0, out=self.service_out)
        if command.startswith("appops get"):
            return AdbResult(command=command, ok=True, code=0, out=self.overlay_out)
        if command.startswith("pm grant"):
            return AdbResult(command=command, ok=True, code=0, out="")
        if "am broadcast" in command or "am start" in command:
            return AdbResult(command=command, ok=self.dump_ok, code=0, out=self.dump_out, err=self.dump_err)
        return AdbResult(command=command, ok=True, code=0, out="")

    def run(self, args: list[str], timeout_s: float | None = None, retry: int | None = None) -> AdbResult:
        command = " ".join(args)
        self.calls.append(command)
        if args[:1] == ["install"]:
            if self.install_reject_grant and "-g" in args:
                return AdbResult(
                    command=command,
                    ok=False,
                    code=1,
                    err="Failure [INSTALL_FAILED_ABORTED: User rejected permissions]",
                )
            if not self.install_ok:
                return AdbResult(
                    command=command,
                    ok=False,
                    code=1,
                    err=self.install_error or "Failure [INSTALL_FAILED_USER_RESTRICTED]",
                )
            self.installed = True
            return AdbResult(command=command, ok=True, code=0, out="Performing Streamed Install\nSuccess\n")
        if args[:1] == ["uninstall"]:
            return AdbResult(command=command, ok=True, code=0, out="Success\n")
        return AdbResult(command=command, ok=True, code=0, out="")


class ApkStatusTest(unittest.TestCase):
    def test_ready_uses_real_dumpsys_permission_lines(self) -> None:
        probe = ApkProbe(FakeApkClient())  # type: ignore[arg-type]
        status = probe.status()
        self.assertTrue(status.installed)
        self.assertTrue(status.ready)
        self.assertEqual(status.version, "1.0.0")
        self.assertEqual(status.version_code, 1)
        self.assertEqual(status.location_mode, 3)
        self.assertTrue(status.location_enabled)
        self.assertEqual(status.missing_permissions, [])
        for name in REQUIRED_PERMISSIONS:
            self.assertTrue(status.permissions[name], name)
        self.assertIn("就绪", status.describe())

    def test_old_apk_is_ready_but_cannot_collect_gnss(self) -> None:
        """1.0.0 只上报小区：ready 不等于「能采坐标」，否则现场一直以为有 GPS。"""
        status = ApkProbe(
            FakeApkClient(version_code=1, version_name="1.0.0")
        ).status()  # type: ignore[arg-type]
        self.assertTrue(status.ready)
        self.assertFalse(status.supports_gnss)
        self.assertIn("不采集经纬度", status.describe())
        self.assertIn("1.2.0+", status.describe())
        self.assertFalse(status.as_dict()["supports_gnss"])

    def test_new_apk_supports_gnss(self) -> None:
        status = ApkProbe(
            FakeApkClient(version_code=3, version_name="1.3.0")
        ).status()  # type: ignore[arg-type]
        self.assertTrue(status.ready)
        self.assertTrue(status.supports_gnss)
        self.assertNotIn("不采集经纬度", status.describe())

    def test_not_installed_is_not_ready(self) -> None:
        status = ApkProbe(FakeApkClient(installed=False)).status()  # type: ignore[arg-type]
        self.assertFalse(status.installed)
        self.assertFalse(status.ready)
        self.assertEqual(status.reason, "未安装")
        self.assertIn("未安装", status.describe())
        self.assertIn("--install", status.describe())

    def test_location_permission_denied(self) -> None:
        permissions = {name: True for name in REQUIRED_PERMISSIONS}
        permissions["android.permission.ACCESS_FINE_LOCATION"] = False
        status = ApkProbe(FakeApkClient(permissions=permissions)).status()  # type: ignore[arg-type]
        self.assertTrue(status.installed)
        self.assertFalse(status.ready)
        self.assertEqual(status.missing_permissions, ["android.permission.ACCESS_FINE_LOCATION"])
        self.assertIn("未授权定位权限", status.reason)
        self.assertIn("未授权定位权限", status.describe())

    def test_location_switch_off(self) -> None:
        status = ApkProbe(FakeApkClient(location_mode="0")).status()  # type: ignore[arg-type]
        self.assertFalse(status.ready)
        self.assertFalse(status.location_enabled)
        self.assertEqual(status.reason, "手机定位服务已关闭")

    def test_status_cached_until_refresh(self) -> None:
        client = FakeApkClient()
        probe = ApkProbe(client)  # type: ignore[arg-type]
        probe.status()
        calls = len(client.calls)
        probe.status()
        self.assertEqual(len(client.calls), calls)
        probe.status(refresh=True)
        self.assertGreater(len(client.calls), calls)

    def test_as_dict_surface(self) -> None:
        payload = ApkProbe(FakeApkClient()).status().as_dict()  # type: ignore[arg-type]
        self.assertEqual(payload["package"], APK_PACKAGE)
        self.assertTrue(payload["installed"])
        self.assertTrue(payload["ready"])
        self.assertTrue(payload["location_enabled"])
        self.assertEqual(len(payload["permissions"]), len(REQUIRED_PERMISSIONS))
        self.assertFalse(payload["live_running"])
        self.assertIsNone(payload["overlay_allowed"])

    def test_live_service_and_overlay_are_read_only(self) -> None:
        client = FakeApkClient(
            service_out=SERVICE_RUNNING_TEXT,
            overlay_out=OVERLAY_ALLOWED_TEXT,
        )
        status = ApkProbe(client).status()  # type: ignore[arg-type]
        self.assertTrue(status.live_running)
        self.assertTrue(status.overlay_allowed)
        self.assertIn("手机端持续定位运行中", status.describe())
        # 只读：允许 dumpsys / appops get，绝不允许启停服务或修改 appops
        joined = "\n".join(client.calls).lower()
        self.assertIn("dumpsys activity services", joined)
        self.assertIn("appops get", joined)
        for forbidden in ("startservice", "stopservice", "appops set", "am start"):
            self.assertNotIn(forbidden, joined)

    def test_live_status_is_not_confused_with_stopped_or_old_apk(self) -> None:
        stopped = ApkProbe(FakeApkClient(service_out=SERVICE_STOPPED_TEXT)).status()  # type: ignore[arg-type]
        self.assertFalse(stopped.live_running)
        self.assertIn("未开启", stopped.describe())

        old_apk = ApkProbe(
            FakeApkClient(service_out="  ServiceRecord{abc u0 com.other.app/.ProbeService}\n")
        ).status()  # type: ignore[arg-type]
        self.assertFalse(old_apk.live_running)

    def test_live_running_helper(self) -> None:
        client = FakeApkClient(service_out=SERVICE_RUNNING_TEXT)
        self.assertTrue(ApkProbe(client).live_running())  # type: ignore[arg-type]
        self.assertTrue(any("dumpsys activity services" in c for c in client.calls))

    def test_overlay_appop_parsing(self) -> None:
        allowed = ApkProbe(FakeApkClient(overlay_out=OVERLAY_ALLOWED_TEXT)).status()  # type: ignore[arg-type]
        denied = ApkProbe(FakeApkClient(overlay_out=OVERLAY_DEFAULT_TEXT)).status()  # type: ignore[arg-type]
        unknown = ApkProbe(FakeApkClient(overlay_out="")).status()  # type: ignore[arg-type]
        self.assertIs(allowed.overlay_allowed, True)
        self.assertIs(denied.overlay_allowed, False)
        self.assertIsNone(unknown.overlay_allowed)



class DumpCommandTest(unittest.TestCase):
    def test_broadcast_first_then_activity_fallback_then_cat(self) -> None:
        self.assertTrue(DUMP_COMMAND.startswith("am broadcast -n com.g4test.cellprobe/.DumpReceiver"))
        self.assertIn("if [ ! -s", DUMP_COMMAND)
        self.assertIn("am start -W -n com.g4test.cellprobe/.CellDumpActivity", DUMP_COMMAND)
        self.assertLess(DUMP_COMMAND.index("am broadcast"), DUMP_COMMAND.index("am start"))
        self.assertLess(DUMP_COMMAND.index("am start"), DUMP_COMMAND.index("cat "))
        self.assertIn(APK_FILE, DUMP_COMMAND)

    def test_missing_file_is_not_reported_as_adb_failure(self) -> None:
        # APK 未安装时 cat 退出码非 0，末尾 || true 保证整条命令仍算成功
        self.assertTrue(DUMP_COMMAND.rstrip().endswith("|| true"))

    def test_reset_removes_stale_file_first(self) -> None:
        self.assertTrue(RESET_DUMP_COMMAND.startswith(f"rm -f {APK_FILE}"))
        self.assertIn(DUMP_COMMAND, RESET_DUMP_COMMAND)


class DumpReadTest(unittest.TestCase):
    def test_reads_current_dump(self) -> None:
        client = FakeApkClient(dump_out=load_fixture("cellinfo_dump.json"))
        probe = ApkProbe(client)  # type: ignore[arg-type]
        dump, error = probe.read_dump()
        self.assertIsNone(error)
        self.assertIsNotNone(dump)
        assert dump is not None
        self.assertTrue(dump.ok)
        self.assertEqual(dump.sdk, 37)  # 夹具取自 Android 16 真机
        self.assertEqual(len(dump.subs), 2)
        cell = dump.serving_cell()
        assert cell is not None
        self.assertEqual(cell.pci, 42)
        self.assertEqual(cell.ci, 139814401)
        self.assertEqual(cell.band, "B40")
        self.assertEqual(len(dump.neighbors()), 2)
        # 单次 adb 往返：一条 shell 就够
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0], RESET_DUMP_COMMAND)

    def test_foreground_dump_uses_activity_channel(self) -> None:
        client = FakeApkClient(dump_out=load_fixture("cellinfo_dump.json"))
        dump, error = ApkProbe(client).read_dump(foreground=True)  # type: ignore[arg-type]
        self.assertIsNone(error)
        self.assertIsNotNone(dump)
        self.assertEqual(client.calls[0], FOREGROUND_DUMP_COMMAND)
        self.assertNotIn("am broadcast", client.calls[0])
        self.assertIn("CellDumpActivity", client.calls[0])

    def test_empty_output_degrades_with_reason(self) -> None:
        dump, error = ApkProbe(FakeApkClient(dump_out="")).read_dump()  # type: ignore[arg-type]
        self.assertIsNone(dump)
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("辅助 APK 无输出", error)

    def test_ok_false_returns_reason(self) -> None:
        payload = '{"ok": false, "source": "apk", "error": "定位权限未授予", "subs": []}'
        dump, error = ApkProbe(FakeApkClient(dump_out=payload)).read_dump()  # type: ignore[arg-type]
        self.assertIsNotNone(dump)
        self.assertEqual(error, "定位权限未授予")

    def test_shell_failure_returns_reason(self) -> None:
        client = FakeApkClient(dump_out="", dump_ok=False, dump_err="error: device offline")
        dump, error = ApkProbe(client).read_dump()  # type: ignore[arg-type]
        self.assertIsNone(dump)
        self.assertEqual(error, "error: device offline")

    def test_dump_to_file(self) -> None:
        client = FakeApkClient(dump_out=load_fixture("cellinfo_dump.json"))
        probe = ApkProbe(client)  # type: ignore[arg-type]
        with tempfile.TemporaryDirectory() as workdir:
            target = Path(workdir) / "raw" / "cells.json"
            saved = probe.dump_to_file(target)
            self.assertEqual(saved, target)
            self.assertEqual(saved.read_text(encoding="utf-8"), client.dump_out)


class InstallTest(unittest.TestCase):
    def test_install_then_ready(self) -> None:
        client = FakeApkClient()
        probe = ApkProbe(client)  # type: ignore[arg-type]
        with tempfile.TemporaryDirectory() as workdir:
            apk = Path(workdir) / "app-debug.apk"
            apk.write_bytes(b"PK\x03\x04")
            message = probe.install(apk)
            self.assertIn("Success", message)
        status = probe.status()
        self.assertTrue(status.ready)
        self.assertTrue(any(call.startswith("install -r -g") for call in client.calls))

    def test_install_missing_file_raises(self) -> None:
        probe = ApkProbe(FakeApkClient())  # type: ignore[arg-type]
        with self.assertRaises(CollectorError):
            probe.install(Path(tempfile.gettempdir()) / "not-exists-app.apk")

    def test_install_retries_without_grant_when_rom_rejects(self) -> None:
        client = FakeApkClient(installed=False, install_reject_grant=True)
        probe = ApkProbe(client)  # type: ignore[arg-type]
        with tempfile.TemporaryDirectory() as workdir:
            apk = Path(workdir) / "app-debug.apk"
            apk.write_bytes(b"PK\x03\x04")
            message = probe.install(apk)
        self.assertIn("Success", message)
        install_calls = [call for call in client.calls if call.startswith("install")]
        self.assertEqual(len(install_calls), 2)
        self.assertIn("-g", install_calls[0])
        self.assertNotIn("-g", install_calls[1])
        self.assertTrue(client.installed)

    def test_install_failure_includes_actionable_hint(self) -> None:
        client = FakeApkClient(
            installed=False,
            install_ok=False,
            install_error="Failure [INSTALL_FAILED_USER_RESTRICTED]",
        )
        probe = ApkProbe(client)  # type: ignore[arg-type]
        with tempfile.TemporaryDirectory() as workdir:
            apk = Path(workdir) / "app-debug.apk"
            apk.write_bytes(b"PK\x03\x04")
            with self.assertRaises(CollectorError) as caught:
                probe.install(apk)
        self.assertIn("USB 安装", str(caught.exception))
        self.assertIn("INSTALL_FAILED_USER_RESTRICTED", str(caught.exception))

    def test_grant_returns_each_permission(self) -> None:
        client = FakeApkClient()
        granted = ApkProbe(client).grant()  # type: ignore[arg-type]
        self.assertEqual(set(granted), set(REQUIRED_PERMISSIONS))
        self.assertTrue(all(granted.values()))

    def test_uninstall_reports_success(self) -> None:
        client = FakeApkClient()
        probe = ApkProbe(client)  # type: ignore[arg-type]
        probe.status()
        self.assertEqual(probe.uninstall(), "Success")
        self.assertTrue(any(call.startswith("uninstall ") for call in client.calls))


class FindLocalApkTest(unittest.TestCase):
    def test_picks_newest_apk(self) -> None:
        with tempfile.TemporaryDirectory() as workdir:
            base = Path(workdir)
            old = base / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk"
            old.parent.mkdir(parents=True)
            old.write_bytes(b"old")
            fresh = base / "dist" / "cellprobe.apk"
            fresh.parent.mkdir(parents=True)
            fresh.write_bytes(b"new")
            os.utime(old, (1_700_000_000, 1_700_000_000))
            os.utime(fresh, (1_800_000_000, 1_800_000_000))
            self.assertEqual(find_local_apk(base), fresh)

    def test_returns_none_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as workdir:
            self.assertIsNone(find_local_apk(workdir))
            self.assertIsNone(find_local_apk(Path(workdir) / "missing"))

