"""Single process ownership of the one runtime slot."""

from threading import RLock, Thread

from .lifecycle import Conflict, ExecutionError
from .runtime import TaskRuntime


class TaskManager:
    def __init__(self, runtime_factory=TaskRuntime.simulated):
        self.lock = RLock()
        self.active_runtime = None
        self.runtime_factory = runtime_factory
        self.closed = False

    def get(self, task_id):
        with self.lock:
            rt = self.active_runtime
            return rt if rt and rt.task_id == task_id else None

    def register(self, task, run_id, config):
        with self.lock:
            if self.closed or self.active_runtime:
                raise Conflict("runtime unavailable")
            rt = self.runtime_factory(task.id, task.exploration_id, run_id, config)
            self.active_runtime = rt
            return rt

    def observe(self, rt, callback):
        # Never run a callback on the worker that stop() needs to join.
        def wait():
            rt.handle.join()
            callback(rt.task_id, rt.run_id, rt.control.status())

        Thread(target=wait, name=f"pentora-result-{rt.run_id}", daemon=True).start()

    def stop(self, rt):
        """Confirm shutdown before the service records a stop or deletion."""
        with self.lock:
            if self.active_runtime is not rt:
                raise Conflict("runtime changed")
            try:
                rt.control.stop()
                if rt.handle.is_alive():
                    raise ExecutionError("stop not confirmed")
                result = rt.control.status()
                rt.control.close()
                rt.closed = True
                return result
            except ExecutionError:
                raise
            except Exception as exc:
                raise ExecutionError("stop failed") from exc

    def release(self, rt):
        with self.lock:
            if self.active_runtime is not rt:
                return
            if not rt.closed:
                rt.control.close()
                rt.closed = True
            if rt.handle and rt.handle.is_alive():
                raise ExecutionError("executor did not stop")
            self.active_runtime = None

    def close(self):
        with self.lock:
            self.closed = True
            if self.active_runtime:
                self.release(self.active_runtime)
