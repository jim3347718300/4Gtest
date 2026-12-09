"""点位四周照片采集（自动测试里的可选步骤）。

为什么放在 APK 里而不是用系统相机：
    * 「按朝向分四个象限各拍一张」需要同时拿到相机和方向传感器，
      系统相机既不给指南针读数，也无法把象限信息带回来；
    * 只有应用内 Activity 才能把「拍摄时的朝向 + 照片文件 + SHA-256」
      写成一个 JSON，让 adb 一次性读回。

完整链路：
    1. PC 删除手机端旧的 photos.json 与 photos/<point_id>/；
    2. ``am start -W -n com.g4test.cellprobe/.PointPhotoActivity`` 拉起相机页；
    3. 操作员按提示转动手机（东 45°~135°、南 135°~225°、西 225°~315°、
       北 315°~45°），朝向稳定后自动拍，也可手动拍；每拍一张就更新 photos.json；
    4. PC 每秒轮询 photos.json 拿进度，ok=true 后逐张 ``adb pull``；
    5. PC 对拉回的文件**重新计算 SHA-256**（不信任手机端上报值），
       存到 ``photos/<工程>/<楼层>/p<点位>_<名称>/``，路径与哈希交给
       PointPhotoService 入库（t_point_photo）。

失败语义：任何一步失败都返回 ``PhotoCaptureResult(ok=False, error=中文原因)``，
执行引擎只把它记成「照片步骤未完成」，不阻断射频/Ping/速率/拨测。

English: this module owns the phone handshake and local file verification; it
does not write the database. The PC always re-hashes pulled files, so a
compromised/stale phone-side hash cannot become trusted metadata.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from collector.adb_client import AdbClient
from collector.apk_probe import APK_PACKAGE, PHOTO_MIN_VERSION
from collector.config import ROOT_DIR, CollectorConfig
from db.models import PHOTO_DIRECTION, now_text

logger = logging.getLogger(__name__)

APK_FILES_DIR = f"/sdcard/Android/data/{APK_PACKAGE}/files"
PHOTO_ACTIVITY = f"{APK_PACKAGE}/.PointPhotoActivity"
PHOTO_RESULT_FILE = f"{APK_FILES_DIR}/photos.json"
PHOTO_REMOTE_DIR = f"{APK_FILES_DIR}/photos"

# Keep in sync with PointPhotoActivity.DIRECTIONS/RANGES. The APK is the
# capture authority; this table is used only for validation and UI labels.
DIRECTION_ORDER: tuple[str, ...] = ("east", "south", "west", "north")
DIRECTION_RANGES: dict[str, tuple[int, int]] = {
    "east": (45, 135),
    "south": (135, 225),
    "west": (225, 315),
    "north": (315, 45),
}
TOTAL_PHOTOS = len(DIRECTION_ORDER)

PhotoProgress = Callable[[int, int, str], None]

_SAFE_NAME = re.compile(r"[^\w\-.\u4e00-\u9fff]+")


@dataclass(frozen=True)
class CapturedPhoto:
    """一张已拉回本地并校验过的照片（入库用的最小信息）。

    ``phone_sha256`` is kept for diagnostics only; ``sha256`` is the hash
    recomputed by the PC and is the value persisted in ``t_point_photo``.
    """

    seq: int
    direction: str
    label: str
    heading: float | None
    in_range: bool | None
    file_path: str
    file_name: str
    byte_size: int
    sha256: str
    captured_at: str
    compass_ok: bool
    width: int | None = None
    height: int | None = None
    auto: bool = False
    phone_sha256: str = ""

    @property
    def hash_matches_phone(self) -> bool:
        return bool(self.phone_sha256) and self.phone_sha256.lower() == self.sha256.lower()


@dataclass(frozen=True)
class PhotoCaptureResult:
    """一次四周照片采集的结果（界面直接展示 message，不抛异常）。"""

    ok: bool
    message: str
    photos: tuple[CapturedPhoto, ...] = ()
    error: str = ""
    compass_available: bool | None = None
    folder: str = ""
    duration_s: float = 0.0
    warnings: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        if not self.ok:
            return self.message or self.error or "四周照片采集失败"
        labels = "、".join(photo.label for photo in self.photos)
        text = f"{len(self.photos)} 张（{labels}），SHA-256 已记录"
        if self.warnings:
            text += f"（{'；'.join(self.warnings)}）"
        return text


def sha256_file(path: Path) -> str:
    """流式计算文件 SHA-256（大图也不整块进内存）。"""
    import hashlib

    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_name(value: object, fallback: str) -> str:
    text = _SAFE_NAME.sub("_", str(value or "").strip()).strip("._")
    return text or fallback


def _quote(value: str) -> str:
    """am start 的字符串 extra：去掉 shell 元字符后用双引号包起来。"""
    text = "".join(ch for ch in str(value or "") if ch not in '"`$\\\r\n')
    return f'"{text}"'


def _first_line(text: str) -> str:
    for line in str(text or "").splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _error_line(text: str) -> str:
    """优先返回含 error / exception / permission 的一行，便于现场定位失败原因。"""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    for line in lines:
        lowered = line.lower()
        if "error" in lowered or "exception" in lowered or "permission" in lowered:
            return line
    return lines[0] if lines else ""


def _as_int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


class PhotoCapture:
    """通过 adb 驱动手机端拍照页，并把照片落到本地 + 计算哈希。"""

    def __init__(
        self,
        client: AdbClient,
        *,
        config: CollectorConfig | None = None,
        root: Path | str | None = None,
        poll_interval_s: float = 1.0,
        timeout_s: float | None = None,
    ) -> None:
        self.client = client
        self.config = config or CollectorConfig.from_env()
        self.root = Path(root) if root is not None else ROOT_DIR
        self.photo_root = Path(self.config.photo_dir)
        self.poll_interval_s = max(0.2, float(poll_interval_s))
        self.timeout_s = float(timeout_s if timeout_s is not None else self.config.photo_timeout_s)

    # ------------------------------------------------------------------
    # 可用性（执行前自检用：只读，不启动相机）
    # ------------------------------------------------------------------
    def ready(self) -> tuple[bool, str]:
        """检查 APK 版本 / 相机权限；返回 (是否可用, 中文说明)。"""
        from collector.apk_probe import ApkProbe

        try:
            status = ApkProbe(self.client).status(refresh=True)
        except Exception as exc:  # noqa: BLE001 - 自检只汇总原因
            return False, f"无法读取辅助 APK 状态：{exc}"
        if not status.installed:
            return False, "辅助 APK 未安装（可通过「初始化手机」安装）"
        if not status.supports_photo:
            return False, (
                f"APK v{status.version or '?'} 没有拍照功能，需升级到 {PHOTO_MIN_VERSION}+"
            )
        if not status.permissions.get("android.permission.CAMERA", False):
            return False, "未授权相机权限（可通过「初始化手机」补授权）"
        return True, f"APK v{status.version or '?'} 支持四周照片"

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    def capture(
        self,
        point_id: int,
        *,
        point_name: str = "",
        project_no: str = "",
        floor: str = "",
        stop_event: Any | None = None,
        on_progress: PhotoProgress | None = None,
    ) -> PhotoCaptureResult:
        """拉起手机相机并等待四向拍完；返回结果而不是抛异常。"""
        started = time.perf_counter()
        point_id = int(point_id)
        self._reset_remote(point_id)
        log = self._start_activity(point_id, point_name)
        if log is not None:
            return self._failure(
                f"无法启动手机端拍照界面：请确认已安装 {PHOTO_MIN_VERSION}+ 辅助 APK、"
                f"手机已解锁（{log}）",
                started,
            )

        payload = self._wait_for_result(stop_event=stop_event, on_progress=on_progress)
        if payload is None:
            self._dismiss()
            return self._failure(
                f"等待手机拍照超时（{self.timeout_s:g}s）：请确认手机已解锁、"
                "相机权限已授权，并现场按提示朝向东/南/西/北各拍一张",
                started,
            )
        if isinstance(payload, str):
            self._dismiss()
            return self._failure(payload, started)

        try:
            photos, warnings = self._pull_photos(
                payload, point_id, point_name, project_no, floor
            )
        except Exception as exc:  # noqa: BLE001 - 磁盘/权限异常也要变成可展示结果
            logger.exception("保存四周照片失败：point_id=%s", point_id)
            return self._failure(f"保存四周照片失败：{exc}", started)
        if isinstance(photos, str):
            return self._failure(photos, started)
        folder = photos[0].file_path.rsplit("/", 1)[0] if photos else ""
        compass = payload.get("compass_available")
        result = PhotoCaptureResult(
            ok=True,
            message=f"{len(photos)} 张照片已保存并校验",
            photos=tuple(photos),
            compass_available=bool(compass) if compass is not None else None,
            folder=folder,
            duration_s=round(time.perf_counter() - started, 2),
            warnings=tuple(warnings),
            raw=payload,
        )
        logger.info("四周照片采集完成：point_id=%s，%s", point_id, result.summary())
        return result

    # ------------------------------------------------------------------
    # 手机端交互
    # ------------------------------------------------------------------
    def _reset_remote(self, point_id: int) -> None:
        self._shell(
            f"rm -rf {PHOTO_RESULT_FILE} {PHOTO_REMOTE_DIR}/{int(point_id)}",
            timeout_s=max(10.0, float(self.client.shell_timeout_s)),
        )

    def _start_activity(self, point_id: int, point_name: str) -> str | None:
        """启动拍照页；成功返回 None，失败返回可展示的一行原因。"""
        command = (
            f"am start -W -n {PHOTO_ACTIVITY} "
            f"--ei point_id {int(point_id)} --es point_name {_quote(point_name)}"
        )
        result = self._shell(command, timeout_s=max(20.0, float(self.client.shell_timeout_s)))
        text = f"{result.out or ''}\n{result.err or ''}"
        lowered = text.lower()
        if not result.ok or "error" in lowered or "does not exist" in lowered:
            return _error_line(text) or f"exit={result.code}"
        return None

    def _wait_for_result(
        self,
        *,
        stop_event: Any | None,
        on_progress: PhotoProgress | None,
    ) -> dict[str, Any] | str | None:
        """轮询 photos.json；返回 payload / 失败原因字符串 / None（超时）。"""
        deadline = time.monotonic() + self.timeout_s
        last_done = -1
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return "操作员停止，已关闭手机拍照界面"
            result = self._shell(
                f"cat {PHOTO_RESULT_FILE} 2>/dev/null || true",
                timeout_s=max(10.0, float(self.client.shell_timeout_s)),
            )
            payload = self._parse(result.out)
            if payload is not None:
                done = _as_int(payload.get("done"), 0)
                total = _as_int(payload.get("total"), TOTAL_PHOTOS) or TOTAL_PHOTOS
                if done != last_done and on_progress is not None:
                    labels = [PHOTO_DIRECTION.get(name, name) for name in DIRECTION_ORDER[:done]]
                    suffix = f"（已拍 {'、'.join(labels)}）" if labels else ""
                    on_progress(done, total, f"已拍 {done}/{total} 张{suffix}")
                last_done = done
                if payload.get("ok"):
                    return payload
                error = str(payload.get("error") or "").strip()
                if error and payload.get("finished"):
                    return f"手机端拍照失败：{error}"
            wait = self.poll_interval_s
            if stop_event is not None:
                stop_event.wait(wait)
            else:
                time.sleep(wait)
        return None

    def _dismiss(self) -> None:
        """用返回键关掉拍照页（手机端已退出时忽略失败）。"""
        self._shell("input keyevent 4", timeout_s=max(8.0, float(self.client.shell_timeout_s)))

    def _shell(self, command: str, *, timeout_s: float) -> Any:
        return self.client.shell(command, timeout_s=timeout_s, retry=0)

    @staticmethod
    def _parse(text: str) -> dict[str, Any] | None:
        content = str(text or "").strip()
        if not content:
            return None
        try:
            value = json.loads(content)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None


    # ------------------------------------------------------------------
    # 拉取 / 校验 / 落盘
    # ------------------------------------------------------------------
    def _pull_photos(
        self,
        payload: dict[str, Any],
        point_id: int,
        point_name: str,
        project_no: str,
        floor: str,
    ) -> tuple[list[CapturedPhoto] | str, list[str]]:
        items = payload.get("photos")
        if not isinstance(items, list) or len(items) != TOTAL_PHOTOS:
            count = len(items) if isinstance(items, list) else 0
            return f"手机端只返回 {count}/{TOTAL_PHOTOS} 张照片", []
        items = sorted(items, key=lambda item: _as_int(item.get("seq"), 0))
        directions = [str(item.get("direction") or "") for item in items]
        if set(directions) != set(DIRECTION_ORDER):
            return f"手机端照片方向不完整：{directions}", []

        self.photo_root.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix=".incoming-", dir=str(self.photo_root)))
        try:
            staged: list[tuple[dict[str, Any], Path]] = []
            for item in items:
                remote = str(item.get("file") or "").strip()
                if not remote:
                    return "手机端返回的照片路径为空", []
                direction = str(item.get("direction"))
                local = temp_dir / f"{int(item.get('seq') or 0)}_{direction}.jpg"
                pulled = self.client.run(
                    ["pull", remote, str(local)],
                    timeout_s=max(60.0, float(self.client.command_timeout_s)),
                    retry=0,
                )
                if not pulled.ok or not local.is_file() or local.stat().st_size <= 0:
                    detail = _first_line(pulled.err or pulled.out) or "无文件"
                    return f"拉取照片失败：{remote}（{detail}）", []
                staged.append((item, local))

            target_dir = (
                self.photo_root
                / _safe_name(project_no, "未分工程")
                / _safe_name(floor, "未分楼层")
                / f"p{point_id}_{_safe_name(point_name, '点位')}"
            )
            if target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=True)
            target_dir.mkdir(parents=True, exist_ok=True)

            photos: list[CapturedPhoto] = []
            warnings: list[str] = []
            compass_ok = bool(payload.get("compass_available"))
            for item, staged_file in staged:
                direction = str(item.get("direction"))
                seq = int(item.get("seq") or len(photos) + 1)
                final = target_dir / f"{seq}_{direction}.jpg"
                shutil.copy2(staged_file, final)
                digest = sha256_file(final)
                phone_digest = str(item.get("sha256") or "")
                if phone_digest and phone_digest.lower() != digest.lower():
                    warnings.append(f"{PHOTO_DIRECTION.get(direction, direction)}照片哈希与手机端不一致")
                photos.append(
                    CapturedPhoto(
                        seq=seq,
                        direction=direction,
                        label=str(item.get("label") or PHOTO_DIRECTION.get(direction, direction)),
                        heading=_as_float(item.get("heading")),
                        in_range=_as_bool(item.get("in_range")),
                        file_path=self._relative(final),
                        file_name=final.name,
                        byte_size=final.stat().st_size,
                        sha256=digest,
                        captured_at=str(item.get("time") or now_text()),
                        compass_ok=compass_ok,
                        width=_as_optional_int(item.get("width")),
                        height=_as_optional_int(item.get("height")),
                        auto=bool(item.get("auto")),
                        phone_sha256=phone_digest,
                    )
                )
            return photos, warnings
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def _relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root.resolve()).as_posix()
        except (ValueError, OSError):
            return path.as_posix()

    @staticmethod
    def _failure(message: str, started: float) -> PhotoCaptureResult:
        logger.warning("四周照片采集失败：%s", message)
        return PhotoCaptureResult(
            ok=False,
            message=message,
            error=message,
            duration_s=round(time.perf_counter() - started, 2),
        )


def _as_float(value: object) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _as_optional_int(value: object) -> int | None:
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _as_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in {"1", "true", "yes"}:
        return True
    if text in {"0", "false", "no"}:
        return False
    return None

