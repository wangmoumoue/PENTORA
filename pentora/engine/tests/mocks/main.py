"""仅供本地测试的只读会话。请求字段和回执不属于正式 Agent 协议。"""

import asyncio
from dataclasses import dataclass, field
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import ConfigDict, Field, model_validator

from pentora.graphs.common import Label, PositiveID, RequestBody
from pentora.tasks.lifecycle import Conflict, TaskNotFound


class MockQuery(RequestBody):
    model_config = ConfigDict(frozen=True, extra="forbid")
    task_id: PositiveID
    request_id: Label
    segment: Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)] = 0
    kind: Literal["summary", "goals", "work", "assets", "finding", "history"] = "summary"
    record_id: PositiveID | None = None

    @model_validator(mode="after")
    def check_record(self):
        if (self.kind in ("work", "finding")) != (self.record_id is not None):
            raise ValueError("record_id required only for work or finding")
        return self


@dataclass(frozen=True)
class MockReceipt:
    query: MockQuery
    turn_id: str
    _owner: object = field(repr=False)
    _result: asyncio.Future = field(repr=False)


@dataclass
class _Turn:
    receipt: MockReceipt
    phase: str = "accepted"
    cancel_requested: bool = False
    handle: asyncio.Task | None = None


class MockMainAgent:
    """由测试应用持有，所有登记、取消和清理在同一调用方事件循环完成。"""

    def __init__(self, tasks, graph, assets, findings, *, allowed_tasks):
        self._loop = asyncio.get_running_loop()
        self._tasks, self._graph = tasks, graph
        self._assets, self._findings = assets, findings
        self._allowed = frozenset(allowed_tasks)
        if any(type(i) is not int or i <= 0 for i in self._allowed):
            raise ValueError("invalid task scope")
        self._owner = object()
        self._active = {}
        self._closing = False

    def _check(self, task_id):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("wrong session loop")
        if type(task_id) is not int or task_id not in self._allowed:
            raise PermissionError("task unavailable")

    def submit(self, query: MockQuery):
        if not isinstance(query, MockQuery):
            raise TypeError("read-only MockQuery required")
        self._check(query.task_id)
        if self._closing or query.task_id in self._active:
            raise Conflict("session closed or busy")
        ticket = MockReceipt(query, uuid4().hex, self._owner, self._loop.create_future())
        turn = _Turn(ticket)
        self._active[query.task_id] = turn
        try:
            turn.handle = self._loop.create_task(self._run(turn))
        except BaseException:
            del self._active[query.task_id]
            raise
        return ticket

    def status(self, task_id):
        self._check(task_id)
        turn = self._active.get(task_id)
        return turn.phase if turn else "idle"

    def cancel(self, task_id, turn_id):
        self._check(task_id)
        turn = self._active.get(task_id)
        if not turn or turn.receipt.turn_id != turn_id:
            return False
        # 同步查询无法被协程取消。保留占用直到查询线程真正返回。
        turn.cancel_requested = True
        turn.phase = "cancelling"
        return True

    async def wait(self, ticket, timeout=None):
        self._check(ticket.query.task_id)
        if ticket._owner is not self._owner:
            raise PermissionError("unknown session")
        return await asyncio.wait_for(asyncio.shield(ticket._result), timeout)

    async def close(self, timeout=None):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("wrong session loop")
        self._closing = True
        handles = []
        for task_id, turn in list(self._active.items()):
            self.cancel(task_id, turn.receipt.turn_id)
            handles.append(turn.handle)
        if handles:
            _, pending = await asyncio.wait(handles, timeout=timeout)
            if pending:
                raise TimeoutError("session cleanup pending")

    async def _run(self, turn):
        ticket = turn.receipt
        query = ticket.query
        status, data = "cancelled", {}
        try:
            if not turn.cancel_requested:
                turn.phase = "reading"
                status, data = await asyncio.to_thread(self._read, query)
        except (TaskNotFound, LookupError):
            status = "unavailable"
        except Exception:
            status = "failed"
        finally:
            if turn.cancel_requested:
                status, data = "cancelled", {}
            if self._active.get(query.task_id) is turn:
                del self._active[query.task_id]
            ticket._result.set_result(dict(
                task_id=query.task_id, request_id=query.request_id, segment=query.segment,
                turn_id=ticket.turn_id, source="mock", status=status, data=data,
            ))

    def _read(self, query):
        tid, record = query.task_id, query.record_id
        before = self._tasks.detail(tid)
        if query.segment:
            rows = self._graph.list_sessions(tid, after_seq=query.segment - 1, limit=1)
            if not rows or rows[0]["seq"] != query.segment:
                return "unavailable", {}
        # 只投影合成验证需要的标识与状态，不返回消息、证据内容或操作原因。
        if query.kind == "summary":
            data = {"exploration_id": before["exploration_id"]}
        elif query.kind == "goals":
            data = {"goals": [(g["id"], g["state"]) for g in self._graph.list_goals(tid)["goals"]]}
        elif query.kind == "assets":
            data = {"counts": self._assets.counts(tid)}
        elif query.kind == "work":
            node = self._graph.get_node(tid, record)
            if node["kind"] != "intent":
                return "unavailable", {}
            data = {"work_id": record, "state": node["state"]}
        elif query.kind == "finding":
            row = self._findings.get(tid, record)
            data = {k: row[k] for k in ("id", "status", "verification_status")}
        elif query.kind == "history":
            data = {"actions": [r["metadata"]["action"] for r in self._tasks.history(tid, 0, 20)]}
        else:
            return "unavailable", {}
        after = self._tasks.detail(tid)
        if any(after[k] != before[k] for k in ("run_id", "status", "exploration_id")):
            return "stale", {}
        return "ok", dict(data, run_id=after["run_id"], task_status=after["status"].value)
