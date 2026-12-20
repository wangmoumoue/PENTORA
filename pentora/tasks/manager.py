"""管理当前进程中唯一的任务运行名额。"""

from contextlib import contextmanager
import logging
from threading import Lock, RLock, Thread, current_thread
from time import sleep

from .lifecycle import Conflict, ExecutionError
from .runtime import TaskRuntime

logger = logging.getLogger(__name__)


class _Busy(Conflict):
    """控制命令占用期间，观察线程稍后再试。"""


class TaskManager:
    timeout = 0.5

    def __init__(self, runtime_factory=TaskRuntime.simulated):
        self.lock = RLock()
        self._gate = Lock()
        self.active_runtime = None
        self.runtime_factory = runtime_factory
        self.closed = False
        self._observer = None

    # 串行化控制命令，名额查询不需要等待执行器。
    @contextmanager
    def command(self, *, internal=False):
        if not self._gate.acquire(timeout=self.timeout if internal else 0.15):
            raise _Busy("task control busy")
        try:
            if self.closed and not internal:
                raise Conflict("service shutting down")
            yield
        finally:
            self._gate.release()

    def get(self, task_id):
        with self.lock:
            rt = self.active_runtime
            return rt if rt and rt.task_id == task_id else None

    def register(self, task, run_id, config):
        rt = self.runtime_factory(task.id, task.exploration_id, run_id, config)
        with self.lock:
            if self.closed or self.active_runtime:
                raise Conflict("runtime unavailable")
            self.active_runtime = rt
            return rt

    # 超时后保留线程句柄，避免对同一执行器重叠发出指令。
    def invoke(self, rt, method, *args):
        if rt.operation and rt.operation.is_alive():
            raise ExecutionError("control pending")
        result = []

        def call():
            try:
                value = getattr(rt.control, method)(*args)
                if method == "start":
                    rt.handle = value
                elif method == "close":
                    rt.closed = True
                result.append(value)
            except BaseException:
                logger.error("control_failed task=%s run=%s op=%s", rt.task_id, rt.run_id, method)

        worker = Thread(target=call, daemon=True, name=f"pentora-{method}-{rt.run_id}")
        rt.operation = worker
        worker.start()
        worker.join(self.timeout)
        if worker.is_alive():
            raise ExecutionError(f"{method} confirmation timeout")
        if not result:
            raise ExecutionError(f"{method} failed")
        return result[0]

    # 同一观察线程负责发现退出、定期复核授权和有界重试。
    def observe(self, rt, callback):
        def watch():
            while self.get(rt.task_id) is rt:
                try:
                    if rt.handle and rt.handle.is_alive():
                        rt.handle.join(0.2)
                        # 停止已受理时等待原线程退出，不消耗数据库结算重试次数。
                        if rt.handle.is_alive() and rt.control.stop_pending:
                            continue
                    else:
                        sleep(0.05)
                    if rt.operation and rt.operation.is_alive():
                        continue
                    with self.command(internal=True):
                        if self.get(rt.task_id) is rt:
                            # 等待控制锁期间，人工停止可能已被受理，避免重复停止和误计重试。
                            if rt.handle and rt.handle.is_alive() and rt.control.stop_pending:
                                continue
                            callback(rt)
                            rt.retries = 0
                except _Busy:
                    continue
                except Exception:
                    rt.last_error = "reconcile_failed"
                    rt.retries += 1
                    logger.error("reconcile_failed task=%s run=%s attempt=%s",
                                 rt.task_id, rt.run_id, rt.retries)
                    if rt.retries >= 3:
                        return
                    sleep(0.1 * rt.retries)

        rt.observer = Thread(target=watch, name=f"pentora-result-{rt.run_id}", daemon=True)
        rt.observer.start()
        self._observer = rt.observer

    def stop(self, rt):
        if rt.handle and rt.handle.is_alive():
            self.invoke(rt, "stop")
            if rt.handle.is_alive():
                raise ExecutionError("stop not confirmed")
        return self.invoke(rt, "status")

    # 只有已确认清理且工作线程退出，才允许复用名额。
    def release(self, rt):
        if not rt.closed:
            self.invoke(rt, "close")
        if rt.handle and rt.handle.is_alive():
            raise ExecutionError("executor did not stop")
        with self.lock:
            if self.active_runtime is rt:
                self.active_runtime = None

    # 即使名额已经释放，也等待最近一次观察回调退出。
    def close(self):
        self.closed = True
        observer = self._observer
        if observer and observer is not current_thread():
            observer.join(self.timeout + 0.3)
            if observer.is_alive():
                raise ExecutionError("observer shutdown timeout")
