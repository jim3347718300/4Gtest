"""数据库层异常体系。

DAO / service 层只抛出这些异常，界面层据此给出中文提示，
避免把 sqlite3 的原始异常泄漏到业务代码中。
"""


class DatabaseError(RuntimeError):
    """数据库层通用异常（SQL 执行失败、连接失败、约束校验失败等）。"""


class SchemaVersionError(DatabaseError):
    """数据库 schema 版本高于程序支持的版本（软件需要升级）。"""


class DuplicateRecordError(DatabaseError):
    """唯一约束冲突（工程编号、楼层+点位名、拨测序号等重复）。"""


class ForeignKeyViolationError(DatabaseError):
    """外键约束冲突（引用的工程 / 采样点不存在）。"""


class RecordNotFoundError(DatabaseError):
    """按主键或业务键查询不到记录。"""
