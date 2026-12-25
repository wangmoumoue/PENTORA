"""应用级引擎。控制线程只投递短操作，不在持锁期间等待循环退出。"""

from concurrent.futures import Future
from threading import Lock

from .models import Components, EngineConfig
from .runtime import EngineRuntime


class ControlUnknown(TimeoutError):
    """回调已开始，调用方须等待实际结果或复核运行状态。"""

    def __init__(self, future):
        super().__init__("control outcome unknown")
        self.future = future


class Engine:
    def __init__(self, exploration_service, asset_service=None, config=None):
        self.exploration_service = exploration_service
        self.asset_service = asset_service
        self.config = config or EngineConfig()
        self.active_runtime = None
        self.lock = Lock()
        self.closed = False

    def _current(self, run_id):
        with self.lock:
            rt = self.active_runtime
            if type(run_id) is not int or rt is None or rt.run_id != run_id:
                raise RuntimeError("no matching engine run")
            return rt

    def start(self, task_id: int, run_id: int, agents: Components | None, *, deferred=False, authorize=None):
        if any(type(i) is not int or i <= 0 for i in (task_id, run_id)):
            raise ValueError("invalid run")
        with self.lock:
            if self.closed or self.active_runtime is not None:
                raise RuntimeError("engine unavailable")
            rt = EngineRuntime(task_id, run_id, self.config, agents, authorize)
            self.active_runtime = rt
            try:
                rt.thread.start()
            except BaseException:
                self.active_runtime = None
                raise
        if not rt.ready.wait(self.config.control_timeout) or rt.state != "running":
            rt.abort_start.set()
            self.stop(run_id)
            self.release(run_id)
            raise RuntimeError("engine startup failed")
        if not deferred:
            try:
                self.activate(run_id)
            except Exception:
                self.stop(run_id)
                self.release(run_id)
                raise
        return rt.thread

    def _call(self, rt, operation):
        # 超时后尚未调度的命令失效，防止迟到的暂停污染后续操作。
        reply = Future()

        def apply():
            if reply.set_running_or_notify_cancel():
                try:
                    reply.set_result(operation())
                except Exception as exc:
                    reply.set_exception(exc)

        if not rt.loop or rt.loop.is_closed() or rt.ending.is_set():
            raise RuntimeError("engine ending")
        rt.loop.call_soon_threadsafe(apply)
        try:
            return reply.result(timeout=self.config.control_timeout)
        except TimeoutError:
            if reply.cancel():
                raise TimeoutError("control cancelled before dispatch") from None
            if reply.done():
                return reply.result()
            raise ControlUnknown(reply) from None

    def activate(self, run_id, remaining=None, sampled_at=None):
        rt = self._current(run_id)
        self._call(rt, lambda: rt.activate(remaining, sampled_at))

    def freeze(self, run_id):
        # 授权不可用时禁止撤销暂停。仍在执行的组件直接进入取消收尾。
        rt = self._current(run_id)

        def apply():
            rt.pause()
            if rt.state == "pausing":
                rt.error = "authorization_unavailable"
                rt.finish("failed")

            return rt.ending.is_set()

        return self._call(rt, apply)

    def notify_agent(self, run_id, kind="recheck", detail=""):
        rt = self._current(run_id)
        return rt.external_event(kind, detail)

    def cancel_work(self, run_id, intent_id, reason="worker_killed"):
        rt = self._current(run_id)
        return rt.cancel_work(intent_id, reason)

    def pause(self, run_id):
        rt = self._current(run_id)
        self._call(rt, rt.pause)
        if not rt.paused.wait(self.config.control_timeout):
            def undo():
                if rt.state in ("paused", "pausing"):
                    rt.resume()
                    rt.gate.set()
            self._call(rt, undo)
            raise TimeoutError("pause not confirmed")

    def resume(self, run_id, *, deferred=False):
        rt = self._current(run_id)

        def apply():
            if rt.state != "paused":
                raise RuntimeError("not paused")
            rt.resume()
            if not deferred:
                rt.activate()
        self._call(rt, apply)

    def notify(self, run_id):
        try:
            rt = self._current(run_id)
            return self._call(rt, rt.wake)
        except ControlUnknown:
            raise
        except (RuntimeError, TimeoutError):
            return False

    def stop(self, run_id):
        rt = self._current(run_id)
        rt.abort_start.set()
        if rt.loop and not rt.ending.is_set() and rt.thread.is_alive():
            try:
                rt.loop.call_soon_threadsafe(rt.finish, "stopped")
            except RuntimeError:
                if not rt.loop.is_closed():
                    raise
        return self.wait(run_id, self.config.control_timeout)

    def wait(self, run_id, timeout=None):
        rt = self._current(run_id)
        rt.thread.join(timeout)
        if rt.thread.is_alive():
            raise TimeoutError("engine cleanup pending")
        return rt.result

    def get_status(self, run_id):
        rt = self._current(run_id)
        return {"run_id": run_id, "state": rt.state, "active": len(rt.active_work),
                "error": rt.error, "alive": rt.thread.is_alive(),
                "waiting_for_components": rt.state == "running" and rt.agents is None,
                "waiting_for_wake": rt.state == "running" and rt.waiting_for_wake}

    def release(self, run_id):
        rt = self._current(run_id)
        if rt.thread.is_alive():
            raise RuntimeError("cleanup pending")
        if rt.error == "cleanup_failed" and not self.closed:
            # 清理失败时保留诊断，直到应用关闭，不能接收下一批次。
            raise RuntimeError("cleanup failed")
        with self.lock:
            if self.active_runtime is rt:
                self.active_runtime = None

    def close(self):
        with self.lock:
            self.closed = True
            rt = self.active_runtime
        if rt:
            self.stop(rt.run_id)
            self.release(rt.run_id)
