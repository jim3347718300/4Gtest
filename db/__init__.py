"""数据访问层（唯一数据持久化底座）。

分层约定（严格单向调用）：

    UI（后续段） -> services（业务/事务编排） -> db.dao（纯 SQL） -> db.database（连接/事务） -> sqlite3

所有展示、统计、导出都必须经由本层从 survey_data.db 读取，
内存只做临时缓存，不做第二份"真数据"。
"""

from db.database import DatabaseManager, SCHEMA_VERSION, default_db_path
from db.exceptions import (
    DatabaseError,
    DuplicateRecordError,
    ForeignKeyViolationError,
    RecordNotFoundError,
    SchemaVersionError,
)

__all__ = [
    "DatabaseManager",
    "SCHEMA_VERSION",
    "default_db_path",
    "DatabaseError",
    "DuplicateRecordError",
    "ForeignKeyViolationError",
    "RecordNotFoundError",
    "SchemaVersionError",
]
