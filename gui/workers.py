"""后台任务：adb / 备份等耗时调用丢到线程池，结果回到 GUI 线程。

Qt 的信号槽跨线程默认队列连接，回调一定在主线程执行，
所以页面里可以直接在 on_done 中刷新界面。
"""

from __future__ import annotations

import logging
import traceback
from typing import Any, Callable

from PyQt5.QtCore import QObject, QRunnable, QThreadPool, pyqtSignal

logger = logging.getLogger(__name__)


class TaskSignals(QObject):
    done = pyqtSignal(object)
    failed = pyqtSignal(object)


class Task(QRunnable):
    """执行一个无参可调用对象，成功/失败通过信号回传。"""

    def __init__(self, fn: Callable[[], Any], name: str = "") -> None:
        super().__init__()
        self.fn = fn
        self.name = name or getattr(fn, "__name__", "task")
        self.signals = TaskSignals()

    def run(self) -> None:  # pragma: no cover - Qt 线程内执行
        try:
            result = self.fn()
        except BaseException as exc:  # noqa: BLE001 - 所有异常都要送回界面
            logger.warning("后台任务失败 %s：%s", self.name, exc)
            logger.debug("%s", traceback.format_exc())
            self.signals.failed.emit(exc)
        else:
            self.signals.done.emit(result)


class TaskRunner:
    """Task 的提交与生命周期管理（持有引用，避免 runnable 被回收）。"""

    def __init__(self, pool: QThreadPool | None = None) -> None:
        self.pool = pool or QThreadPool.globalInstance()
        self._tasks: set[Task] = set()

    def submit(
        self,
        fn: Callable[[], Any],
        on_done: Callable[[Any], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
        *,
        name: str = "",
    ) -> Task:
        task = Task(fn, name=name)
        if on_done is not None:
            task.signals.done.connect(on_done)
        if on_error is not None:
            task.signals.failed.connect(on_error)
        task.signals.done.connect(lambda _result, t=task: self._tasks.discard(t))
        task.signals.failed.connect(lambda _exc, t=task: self._tasks.discard(t))
        self._tasks.add(task)
        self.pool.start(task)
        return task

    def wait(self, timeout_ms: int = 5000) -> bool:
        """退出时等待未完成任务（避免线程还在用数据库连接）。"""
        return self.pool.waitForDone(int(timeout_ms))


def submit_chain(runner: TaskRunner, steps: list[Callable[[], Any]], on_done, on_error) -> None:
    """顺序执行若干无参步骤，全部成功后回调 on_done(最后一步结果)。"""

    def run() -> Any:
        result: Any = None
        for step in steps:
            result = step()
        return result

    runner.submit(run, on_done, on_error)
