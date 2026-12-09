"""DAO 基类：通用 CRUD / 批量写入 / UPSERT，统一约束异常翻译。

子类只需声明 table / pk / columns / model_cls，
所有动态拼接的字段名都先经过白名单校验，杜绝 SQL 注入。
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, ClassVar, Iterable, Mapping, Sequence

from db.database import DatabaseManager
from db.exceptions import (
    DatabaseError,
    DuplicateRecordError,
    ForeignKeyViolationError,
)

_ORDER_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\s+(ASC|DESC))?$", re.IGNORECASE)


class BaseDAO:
    table: ClassVar[str] = ""
    pk: ClassVar[str] = ""
    columns: ClassVar[Sequence[str]] = ()
    model_cls: ClassVar[Any] = None

    def __init__(self, db: DatabaseManager) -> None:
        if not self.table or not self.pk or not self.columns:
            raise TypeError(f"{type(self).__name__} 未定义 table / pk / columns")
        self.db = db
        self._column_set = frozenset(self.columns)

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    @property
    def insert_columns(self) -> tuple[str, ...]:
        return tuple(c for c in self.columns if c != self.pk)

    def _ensure_columns(self, names: Iterable[str]) -> None:
        invalid = [name for name in names if name not in self._column_set]
        if invalid:
            raise ValueError(f"{self.table}: 非法字段 {invalid}")

    @staticmethod
    def _translate_integrity(exc: sqlite3.IntegrityError) -> Exception:
        message = str(exc)
        upper = message.upper()
        if "UNIQUE" in upper or "PRIMARY KEY" in upper:
            return DuplicateRecordError(message)
        if "FOREIGN KEY" in upper:
            return ForeignKeyViolationError(message)
        return DatabaseError(message)

    @staticmethod
    def _validate_order_by(order_by: str) -> str:
        tokens = [token.strip() for token in order_by.split(",") if token.strip()]
        if not tokens:
            raise ValueError("order_by 不能为空")
        for token in tokens:
            if not _ORDER_TOKEN_RE.match(token):
                raise ValueError(f"order_by 非法：{order_by!r}")
        return ", ".join(tokens)

    def _insert_params(self, data: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_columns(data.keys())
        return {c: data[c] for c in self.insert_columns if c in data and data[c] is not None}

    # ------------------------------------------------------------------
    # 插入
    # ------------------------------------------------------------------
    def insert(self, data: Mapping[str, Any]) -> int:
        """插入一行，返回自增主键；data 中为 None 的字段交给数据库默认值。"""
        params = self._insert_params(data)
        if not params:
            raise ValueError(f"{self.table}: 没有可插入的字段")
        sql = (
            f"INSERT INTO {self.table} ({', '.join(params)}) "
            f"VALUES ({', '.join(':' + c for c in params)})"
        )
        try:
            cursor = self.db.execute(sql, params)
        except sqlite3.IntegrityError as exc:
            raise self._translate_integrity(exc) from exc
        return int(cursor.lastrowid or 0)

    def insert_many(
        self,
        rows: Iterable[Mapping[str, Any]],
        columns: Sequence[str] | None = None,
    ) -> int:
        """批量插入，返回实际写入行数；整批在一个事务内由调用方控制。"""
        prepared = [dict(row) for row in rows]
        if not prepared:
            return 0
        for row in prepared:
            self._ensure_columns(row.keys())
        if columns is None:
            columns = tuple(
                c for c in self.insert_columns if any(row.get(c) is not None for row in prepared)
            )
        else:
            columns = tuple(columns)
            self._ensure_columns(columns)
        if not columns:
            raise ValueError(f"{self.table}: 没有可插入的字段")
        params = [{c: row.get(c) for c in columns} for row in prepared]
        sql = (
            f"INSERT INTO {self.table} ({', '.join(columns)}) "
            f"VALUES ({', '.join(':' + c for c in columns)})"
        )
        try:
            cursor = self.db.executemany(sql, params)
        except sqlite3.IntegrityError as exc:
            raise self._translate_integrity(exc) from exc
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------------
    # UPSERT
    # ------------------------------------------------------------------
    def upsert(
        self,
        data: Mapping[str, Any],
        conflict_columns: Sequence[str] | None = None,
        update_columns: Sequence[str] | None = None,
    ) -> int:
        """INSERT ... ON CONFLICT DO UPDATE，返回受影响行数。"""
        conflicts = tuple(conflict_columns or (self.pk,))
        self._ensure_columns(conflicts)
        missing = [c for c in conflicts if c not in data or data[c] is None]
        if missing:
            raise ValueError(f"{self.table}: UPSERT 冲突列缺少取值 {missing}")
        params = self._insert_params(data)
        for column in conflicts:
            params[column] = data[column]
        if update_columns is None:
            updates = tuple(c for c in params if c not in conflicts)
        else:
            # 只更新本次真正提供的列：否则 excluded.<未插入列> 会落成 NULL，
            # 造成「只写 Ping」时把已有下载速率清空。
            updates = tuple(c for c in update_columns if c not in conflicts and c in params)
            self._ensure_columns(updates)
        self._ensure_columns(params.keys())
        columns = list(params)
        sql = (
            f"INSERT INTO {self.table} ({', '.join(columns)}) "
            f"VALUES ({', '.join(':' + c for c in columns)}) "
            f"ON CONFLICT ({', '.join(conflicts)}) "
        )
        sql += (
            "DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in updates)
            if updates
            else "DO NOTHING"
        )
        try:
            cursor = self.db.execute(sql, params)
        except sqlite3.IntegrityError as exc:
            raise self._translate_integrity(exc) from exc
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------------
    # 更新 / 删除
    # ------------------------------------------------------------------
    def update(self, pk_value: Any, **fields: Any) -> int:
        """按主键局部更新，返回受影响行数。"""
        fields.pop(self.pk, None)
        if not fields:
            return 0
        self._ensure_columns(fields.keys())
        params: dict[str, Any] = dict(fields)
        params["_pk_value"] = pk_value
        sql = (
            f"UPDATE {self.table} SET "
            + ", ".join(f"{c} = :{c}" for c in fields)
            + f" WHERE {self.pk} = :_pk_value"
        )
        try:
            cursor = self.db.execute(sql, params)
        except sqlite3.IntegrityError as exc:
            raise self._translate_integrity(exc) from exc
        return int(cursor.rowcount or 0)

    def delete(self, pk_value: Any) -> int:
        return self.delete_where(f"{self.pk} = :pk_value", {"pk_value": pk_value})

    def delete_where(self, where: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> int:
        cursor = self.db.execute(f"DELETE FROM {self.table} WHERE {where}", params)
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def get(self, pk_value: Any) -> sqlite3.Row | None:
        return self.db.query_one(f"SELECT * FROM {self.table} WHERE {self.pk} = ?", (pk_value,))

    def exists(self, pk_value: Any) -> bool:
        return self.get(pk_value) is not None

    def find(
        self,
        where: str | None = None,
        params: Sequence[Any] | Mapping[str, Any] = (),
        order_by: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[sqlite3.Row]:
        sql = f"SELECT * FROM {self.table}"
        if where:
            sql += f" WHERE {where}"
        if order_by:
            sql += f" ORDER BY {self._validate_order_by(order_by)}"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        elif offset:
            sql += " LIMIT -1"
        if offset:
            sql += f" OFFSET {int(offset)}"
        return self.db.query_all(sql, params)

    def count(self, where: str | None = None, params: Sequence[Any] | Mapping[str, Any] = ()) -> int:
        sql = f"SELECT COUNT(*) FROM {self.table}"
        if where:
            sql += f" WHERE {where}"
        return int(self.db.query_scalar(sql, params) or 0)

    def max_value(
        self,
        column: str,
        where: str | None = None,
        params: Sequence[Any] | Mapping[str, Any] = (),
    ) -> Any:
        self._ensure_columns([column])
        sql = f"SELECT MAX({column}) FROM {self.table}"
        if where:
            sql += f" WHERE {where}"
        return self.db.query_scalar(sql, params)

    # ------------------------------------------------------------------
    # 模型转换
    # ------------------------------------------------------------------
    def get_model(self, pk_value: Any):
        row = self.get(pk_value)
        if row is None or self.model_cls is None:
            return None
        return self.model_cls.from_row(row)

    def find_models(self, *args: Any, **kwargs: Any) -> list[Any]:
        if self.model_cls is None:
            raise NotImplementedError(f"{type(self).__name__} 未定义 model_cls")
        return [self.model_cls.from_row(row) for row in self.find(*args, **kwargs)]

