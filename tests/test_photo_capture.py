"""四周照片采集测试：adb 编排、进度、哈希校验、失败与取消、入库覆盖。"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any

from collector.config import CollectorConfig
from collector.errors import AdbResult
from collector.photo_capture import (
    DIRECTION_ORDER,
    PHOTO_MIN_VERSION,
    CapturedPhoto,
    PhotoCapture,
    PhotoCaptureResult,
)
from db.dao.photo_dao import PointPhotoDAO
from db.models import PHOTO_DIRECTION
from services.photo_service import PointPhotoService
from tests.db_base import DatabaseTestCase


def _photo_payload(done: int = 4, *, ok: bool = True, bad_hash: bool = False) -> dict[str, Any]:
    """构造手机端 photos.json（只返回前 done 张）。"""
    photos: list[dict[str, Any]] = []
    for seq, direction in enumerate(DIRECTION_ORDER, start=1):
        data = f"jpeg-{direction}".encode("utf-8")
        digest = "0" * 64 if bad_hash and direction == "south" else hashlib.sha256(data).hexdigest()
        photos.append(
            {
                "seq": seq,
                "direction": direction,
                "label": PHOTO_DIRECTION[direction],
                "heading": 45.0 + 90.0 * (seq - 1),
                "in_range": True,
                "file": f"/sdcard/Android/data/com.g4test.cellprobe/files/photos/12/{seq}_{direction}.jpg",
                "relative": f"photos/12/{seq}_{direction}.jpg",
                "bytes": len(data),
                "sha256": digest,
                "time": "2026-12-09 11:00:00",
                "auto": True,
                "width": 1280,
                "height": 720,
            }
        )
    return {
        "ok": ok,
        "version": 1,
        "point_id": 12,
        "compass_available": True,
        "total": 4,
        "done": done,
        "photos": photos[:done],
    }


class FakePhotoClient:
    """替身 adb：am start / cat photos.json / pull / input keyevent。"""

    def __init__(
        self,
        payloads: list[str],
        files: dict[str, bytes],
        *,
        start_text: str = "Status: ok",
    ) -> None:
        self.payloads = list(payloads)
        self.files = dict(files)
        self.start_text = start_text
        self.commands: list[str] = []
        self.shell_timeout_s = 10.0
        self.command_timeout_s = 30.0

    def shell(
        self,
        command: str,
        *,
        timeout_s: float | None = None,
        retry: int | None = None,
    ) -> AdbResult:
        self.commands.append(command)
        if command.startswith("am start"):
            return AdbResult(command, True, 0, self.start_text, "")
        if command.startswith("cat "):
            if not self.payloads:
                return AdbResult(command, True, 0, "", "")
            text = self.payloads[0] if len(self.payloads) == 1 else self.payloads.pop(0)
            return AdbResult(command, True, 0, text, "")
        return AdbResult(command, True, 0, "", "")

    def run(
        self,
        args: list[str],
        *,
        timeout_s: float | None = None,
        retry: int | None = None,
        check: bool = False,
    ) -> AdbResult:
        command = " ".join(str(item) for item in args)
        self.commands.append(command)
        if args and args[0] == "pull":
            remote, local = str(args[1]), Path(str(args[2]))
            data = self.files.get(remote)
            if data is None:
                return AdbResult(command, False, 1, "", "no such file")
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(data)
            return AdbResult(command, True, 0, "1 file pulled", "")
        return AdbResult(command, True, 0, "", "")


def _make_capture(tmp: Path, client: FakePhotoClient, *, timeout_s: float = 3.0) -> PhotoCapture:
    config = CollectorConfig(photo_dir=tmp / "photos", photo_timeout_s=5.0)
    return PhotoCapture(
        client,  # type: ignore[arg-type]
        config=config,
        root=tmp,
        poll_interval_s=0.01,
        timeout_s=timeout_s,
    )


class PhotoCaptureTest(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.create_project("P-PHOTO")
        self.point_id = self.add_point(self.project_id, "1F", "大厅")

    # ------------------------------------------------------------------
    def _remote_files(self) -> dict[str, bytes]:
        return {
            f"/sdcard/Android/data/com.g4test.cellprobe/files/photos/12/{seq}_{direction}.jpg": (
                f"jpeg-{direction}".encode("utf-8")
            )
            for seq, direction in enumerate(DIRECTION_ORDER, start=1)
        }

    def _point_row(self) -> Any:
        from services.query_service import QueryService

        rows = QueryService(self.db).point_list(self.project_id, "1F")
        return [row for row in rows if int(row["point_id"]) == self.point_id][0]

    def test_capture_saves_four_photos_with_sha256(self) -> None:
        running = json.dumps(_photo_payload(2, ok=False), ensure_ascii=False)
        done = json.dumps(_photo_payload(4), ensure_ascii=False)
        client = FakePhotoClient([running, done], self._remote_files())
        capture = _make_capture(self.db_path.parent, client)
        progress: list[tuple[int, int, str]] = []

        result = capture.capture(
            self.point_id,
            point_name="大厅",
            project_no="P-PHOTO",
            floor="1F",
            on_progress=lambda done, total, message: progress.append((done, total, message)),
        )

        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(result.photos), 4)
        self.assertEqual([photo.direction for photo in result.photos], list(DIRECTION_ORDER))
        self.assertEqual(result.photos[0].label, "东")
        self.assertTrue(result.photos[0].file_path.startswith("photos/P-PHOTO/1F/"))
        saved = self.db_path.parent / result.photos[0].file_path
        self.assertTrue(saved.is_file())
        self.assertEqual(result.photos[0].sha256, hashlib.sha256(saved.read_bytes()).hexdigest())
        self.assertTrue(result.photos[0].hash_matches_phone)
        self.assertIn((2, 4, "已拍 2/4 张（已拍 东、南）"), progress)
        self.assertTrue(any("pull" in command for command in client.commands))

        written = PointPhotoService(self.db).save_capture(self.point_id, result)
        self.assertEqual(written, 4)
        rows = PointPhotoDAO(self.db).list_by_point(self.point_id)
        self.assertEqual([row["direction"] for row in rows], list(DIRECTION_ORDER))
        self.assertEqual(rows[0]["sha256"], result.photos[0].sha256)
        self.assertEqual(rows[0]["in_range"], 1)
        self.assertEqual(rows[0]["compass_ok"], 1)
        self.assertEqual(int(self._point_row()["photo_count"] or 0), 4)

    def test_hash_mismatch_is_reported_as_warning(self) -> None:
        done = json.dumps(_photo_payload(4, bad_hash=True), ensure_ascii=False)
        client = FakePhotoClient([done], self._remote_files())
        capture = _make_capture(self.db_path.parent, client)
        result = capture.capture(self.point_id, point_name="大厅", project_no="P-PHOTO", floor="1F")
        self.assertTrue(result.ok)
        self.assertTrue(any("不一致" in item for item in result.warnings), result.warnings)
        # 以 PC 重算的哈希入库，不信任手机端上报值
        self.assertNotEqual(result.photos[1].sha256, "0" * 64)

    def test_missing_activity_reports_apk_version_hint(self) -> None:
        client = FakePhotoClient(
            [],
            {},
            start_text="Starting: Intent { ... }\nError: Activity class "
            "{com.g4test.cellprobe/com.g4test.cellprobe.PointPhotoActivity} does not exist.",
        )
        capture = _make_capture(self.db_path.parent, client)
        result = capture.capture(self.point_id, point_name="大厅")
        self.assertFalse(result.ok)
        self.assertIn(PHOTO_MIN_VERSION, result.message)
        self.assertIn("无法启动手机端拍照界面", result.message)

    def test_stop_event_cancels_and_closes_camera(self) -> None:
        running = json.dumps(_photo_payload(1, ok=False), ensure_ascii=False)
        client = FakePhotoClient([running], self._remote_files())
        capture = _make_capture(self.db_path.parent, client, timeout_s=5.0)
        stop = threading.Event()

        def progress(done: int, _total: int, _message: str) -> None:
            if done >= 1:
                stop.set()

        result = capture.capture(
            self.point_id, point_name="大厅", stop_event=stop, on_progress=progress
        )
        self.assertFalse(result.ok)
        self.assertIn("操作员停止", result.message)
        self.assertTrue(any(command.startswith("input keyevent") for command in client.commands))

    def test_timeout_returns_actionable_message(self) -> None:
        running = json.dumps(_photo_payload(0, ok=False), ensure_ascii=False)
        client = FakePhotoClient([running], {})
        capture = _make_capture(self.db_path.parent, client, timeout_s=0.2)
        result = capture.capture(self.point_id, point_name="大厅")
        self.assertFalse(result.ok)
        self.assertIn("等待手机拍照超时", result.message)
        self.assertTrue(any(command.startswith("input keyevent") for command in client.commands))




class PhotoStoreTest(DatabaseTestCase):
    """PointPhotoService 覆盖写：同一方向重拍只保留最新一张。"""

    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.create_project("P-STORE")
        self.point_id = self.add_point(self.project_id, "2F", "会议室")

    @staticmethod
    def _result(marker: str) -> PhotoCaptureResult:
        photos = tuple(
            CapturedPhoto(
                seq=seq,
                direction=direction,
                label=PHOTO_DIRECTION[direction],
                heading=90.0,
                in_range=True,
                file_path=f"photos/P-STORE/2F/p1/{seq}_{direction}.jpg",
                file_name=f"{seq}_{direction}.jpg",
                byte_size=1024,
                sha256=hashlib.sha256(f"{marker}-{direction}".encode()).hexdigest(),
                captured_at="2026-12-09 12:00:00",
                compass_ok=True,
            )
            for seq, direction in enumerate(DIRECTION_ORDER, start=1)
        )
        return PhotoCaptureResult(ok=True, message="4 张", photos=photos)

    def test_resave_replaces_previous_round(self) -> None:
        service = PointPhotoService(self.db)
        self.assertEqual(service.save_capture(self.point_id, self._result("first")), 4)
        first_digest = PointPhotoDAO(self.db).list_by_point(self.point_id)[0]["sha256"]

        self.assertEqual(service.save_capture(self.point_id, self._result("second")), 4)
        rows = PointPhotoDAO(self.db).list_by_point(self.point_id)
        self.assertEqual(len(rows), 4)
        self.assertNotEqual(rows[0]["sha256"], first_digest)
        self.assertEqual(rows[0]["sha256"], hashlib.sha256(b"second-east").hexdigest())

    def test_failed_capture_does_not_touch_existing_rows(self) -> None:
        service = PointPhotoService(self.db)
        service.save_capture(self.point_id, self._result("first"))
        failed = PhotoCaptureResult(ok=False, message="操作员取消拍照", error="操作员取消拍照")
        self.assertEqual(service.save_capture(self.point_id, failed), 0)
        self.assertEqual(PointPhotoDAO(self.db).count_by_point(self.point_id), 4)
