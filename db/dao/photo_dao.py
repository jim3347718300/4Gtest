"""点位四周照片 t_point_photo 的 DAO（schema v4）。

保存口径：
    * 一个点位最多 4 行（东/南/西/北各一行，UNIQUE(point_id, direction)）；
    * 重新采集时由调用方先 delete_by_point 再整批插入，照片文件同步覆盖；
    * 库里只存相对软件目录的 file_path 与 SHA-256，不存图片 BLOB，
      避免 4 张 × 大量点位的 JPEG 把 survey_data.db 撑大。

English: files and rows are a pair. Delete/insert only through
PointPhotoService so the metadata cannot drift from the photo directory.
"""

from __future__ import annotations

import sqlite3

from db.dao.base_dao import BaseDAO
from db.models import PointPhoto


class PointPhotoDAO(BaseDAO):
    table = "t_point_photo"
    pk = "photo_id"
    columns = (
        "photo_id",
        "point_id",
        "seq",
        "direction",
        "heading",
        "in_range",
        "file_path",
        "file_name",
        "mime_type",
        "byte_size",
        "image_width",
        "image_height",
        "sha256",
        "captured_at",
        "compass_ok",
        "source",
        "raw_json",
    )
    model_cls = PointPhoto

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_by_point(self, point_id: int) -> list[sqlite3.Row]:
        return self.db.query_all(
            "SELECT * FROM t_point_photo WHERE point_id = ? ORDER BY seq, photo_id",
            (point_id,),
        )

    def latest_by_point(self, point_id: int) -> sqlite3.Row | None:
        return self.db.query_one(
            "SELECT * FROM t_point_photo WHERE point_id = ? "
            "ORDER BY captured_at DESC, photo_id DESC LIMIT 1",
            (point_id,),
        )

    def count_by_point(self, point_id: int) -> int:
        return self.count("point_id = ?", (point_id,))

    def directions(self, point_id: int) -> set[str]:
        rows = self.db.query_all(
            "SELECT direction FROM t_point_photo WHERE point_id = ?", (point_id,)
        )
        return {str(row["direction"]) for row in rows}

    # ------------------------------------------------------------------
    # 写入 / 删除
    # ------------------------------------------------------------------
    def delete_by_point(self, point_id: int) -> int:
        return self.delete_where("point_id = ?", (point_id,))
