"""点位四周照片入库服务（t_point_photo）。

职责边界：
    * ``collector.photo_capture`` 只负责「拉起手机相机 + 拉回文件 + 算哈希」；
    * 本服务只负责把结果写进数据库（重新采集时覆盖该点位的 4 行）；
    * 照片文件留在 ``photos/`` 下，库里只存相对路径和 SHA-256。

任何一步失败（未勾选 / 手机端取消 / APK 版本过低）都不会写库，
界面据此显示「未采集」，绝不伪造空照片或 0 字节记录。

English boundary: file capture belongs to ``collector.photo_capture``; this
service persists metadata only. The files stay under ``photos/`` and the DB
stores a relative path plus SHA-256, so projects remain movable between PCs.
"""

from __future__ import annotations

import json
from typing import Any

from collector.photo_capture import CapturedPhoto, PhotoCaptureResult
from db.dao.photo_dao import PointPhotoDAO
from db.database import DatabaseManager


class PointPhotoService:
    """把一次四周照片采集结果写入 / 读出一组方向照片。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.dao = PointPhotoDAO(db)

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def save_capture(self, point_id: int, result: PhotoCaptureResult) -> int:
        """覆盖保存一个点位的四向照片，返回写入行数（失败结果返回 0）。"""
        if not result.ok or not result.photos:
            return 0
        rows = [self._row(int(point_id), photo) for photo in result.photos]
        # English: replace-as-a-set keeps the four directions consistent; a
        # partial camera run must not leave a mix of old and new headings.
        with self.db.transaction():
            self.dao.delete_by_point(int(point_id))
            written = self.dao.insert_many(rows)
        return int(written)

    @staticmethod
    def _row(point_id: int, photo: CapturedPhoto) -> dict[str, Any]:
        raw = {
            "auto": photo.auto,
            "in_range": photo.in_range,
            "phone_sha256": photo.phone_sha256,
        }
        return {
            "point_id": point_id,
            "seq": int(photo.seq),
            "direction": photo.direction,
            "heading": photo.heading,
            "in_range": None if photo.in_range is None else (1 if photo.in_range else 0),
            "file_path": photo.file_path,
            "file_name": photo.file_name,
            "mime_type": "image/jpeg",
            "byte_size": int(photo.byte_size),
            "image_width": photo.width,
            "image_height": photo.height,
            "sha256": photo.sha256,
            "captured_at": photo.captured_at,
            "compass_ok": 1 if photo.compass_ok else 0,
            "source": "apk",
            "raw_json": json.dumps(raw, ensure_ascii=False),
        }

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def list_by_point(self, point_id: int) -> list[dict[str, Any]]:
        return [dict(row) for row in self.dao.list_by_point(int(point_id))]

    def count_by_point(self, point_id: int) -> int:
        return self.dao.count_by_point(int(point_id))

    def delete_by_point(self, point_id: int) -> int:
        return self.dao.delete_by_point(int(point_id))
