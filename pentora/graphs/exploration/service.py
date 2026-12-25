"""任务内的探索操作。带 _in 的方法沿用上层事务。"""

from datetime import datetime, timezone
from contextlib import contextmanager, nullcontext
from typing import Annotated, Literal

from pydantic import Field, validate_call

from ...tasks.access import require_task
from ...tasks.lifecycle import Conflict, InvalidConfiguration, TaskNotFound
from ...tasks.models import Constraint
from ..common import Description, MAX_ID, PositiveID
from .models import (
    STATES_BY_KIND, ActivityWrite, ConstraintWrite, EdgeKind, EdgeWrite,
    ExplorationStatus, GoalWrite, NodePatch, NodeRecord, NodeWrite,
)
from .store import ExplorationStore

Cursor = Annotated[int, Field(strict=True, ge=0, le=MAX_ID)]
Limit = Annotated[int, Field(strict=True, ge=1, le=100)]
INHERITED = {"done", "blocked", "exhausted", "stopped"}
FINISHED = {"met", "abandoned", "done", "exhausted", "stopped", "deleted", "consumed", "superseded"}
# 只检查手工记录的状态变化，不触发执行或任务调度。
TRANSITIONS = {
    "goal": {"open": {"met", "abandoned"}},
    "intent": {
        "open": {"running", "blocked", "stopped", "deleted"},
        "running": {"paused", "done", "blocked", "stopped", "exhausted"},
        "paused": {"running", "stopped"},
        "blocked": {"open", "running", "stopped", "exhausted"},
    },
    "fact": {"confirmed": {"dismissed"}, "dismissed": {"confirmed"}},
    "hint": {"active": {"consumed"}},
    "digest": {"active": {"superseded"}},
}


def node_record(row):
    # 直接调用也按公开字段投影，不携带内部领取令牌。
    return NodeRecord.model_validate(row).model_dump()


def goal_response(row):
    payload = row["payload"]
    result = {
        "id": str(row["id"]), "text": payload.get("text", payload.get("summary", "")),
        "state": row["state"], "ts": row["created_at"].isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    if row["origin"]:
        result["origin"] = row["origin"]
    if payload.get("vulnclass"):
        result["vulnclass"] = payload["vulnclass"]
    return result


def _normalize_intent_schedule(payload):
    out = dict(payload)
    if "not_before" not in out:
        out.pop("not_before_unix", None)
        return out
    raw = out.get("not_before")
    if not isinstance(raw, str) or not raw.strip() or "T" not in raw:
        raise InvalidConfiguration("not_before must be an RFC3339 timestamp with timezone")
    try:
        due = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise InvalidConfiguration("not_before must be an RFC3339 timestamp with timezone") from None
    if due.tzinfo is None or due.utcoffset() is None:
        raise InvalidConfiguration("not_before must include timezone")
    sec = int(due.timestamp()) + (1 if due.microsecond else 0)
    out["not_before"] = due.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    out["not_before_unix"] = sec
    return out


def normalized_content(kind, payload, state, reason):
    if kind == "intent":
        payload = _normalize_intent_schedule(payload)
    if kind == "goal":
        key = "text" if "text" in payload else "summary"
        goal = GoalWrite(text=payload.get(key), vulnclass=payload.get("vulnclass", ""))
        payload = {**payload, key: goal.text}
        if "vulnclass" in payload:
            payload["vulnclass"] = goal.vulnclass
    if (state == "blocked") != (reason is not None):
        raise InvalidConfiguration("blocked_reason is required only for blocked nodes")
    return payload


def filter_values(raw, allowed, field):
    if not raw:
        return []
    values = [value.strip() for value in raw.split(",")]
    if any(value not in allowed for value in values):
        raise InvalidConfiguration(f"invalid node {field} filter")
    return values



_MATERIAL_PUBLIC_FIELDS = ("contract_version", "goal_id", "work_id", "operation", "source")


def public_node(node):
    """普通查询的节点投影：材料 intent/fact 仅保留业务摘要，不返回原始材料或内部回执。"""
    data = node.model_dump(mode="json") if hasattr(node, "model_dump") else dict(node)
    payload = data.get("payload")
    kind = data.get("kind") or data.get("type")
    if (isinstance(payload, dict) and payload.get("contract_version") == "material-v1"
            and kind in ("intent", "fact")):
        data["payload"] = {k: payload[k] for k in _MATERIAL_PUBLIC_FIELDS if k in payload}
    return data


class ExplorationService:
    def __init__(self, database, store=None):
        self.db = database
        self.store = store or ExplorationStore()

    @contextmanager
    def _read(self):
        with self.db.connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield conn

    @contextmanager
    def _write(self, task_id, conn=None):
        with self.db.connect() if conn is None else nullcontext(conn) as conn:
            task = require_task(conn, task_id, writable=True)
            yield conn, task["exploration_id"]

    @validate_call
    def initialize_in(self, conn, goal: Annotated[Description, Field(min_length=1)],
                      description: Description = "", constraints: tuple[Constraint, ...] = ()):
        """任务尚未创建，只初始化探索及其原始记录。"""
        exp = self.store.initialize(conn, goal, description)
        payload = {"summary": goal, "description": description, "goal": goal}
        self.store.insert_node(conn, exp, "fact", "origin", payload, origin="system")
        for rule in constraints:
            self.store.initial_constraint(conn, exp, rule)
        return exp

    @validate_call
    def get_exploration(self, task_id: PositiveID):
        with self._read() as conn:
            return self.store.exploration(conn, task_id)

    @validate_call
    def update_status(self, task_id: PositiveID, body: ExplorationStatus):
        with self._write(task_id) as (conn, exp):
            current = self.store.exploration(conn, task_id, lock=True)
            if current["status"] == body.status:
                return current
            row = self.store.status(conn, exp, body.status)
            self.store.log_activity(conn, exp, "status_changed", f'{current["status"]} → {body.status}')
            return row

    @validate_call
    def get_node(self, task_id: PositiveID, node_id: PositiveID):
        with self._read() as conn:
            exp = require_task(conn, task_id)["exploration_id"]
            return public_node(node_record(self.store.node(conn, exp, node_id)))

    def _editable(self, conn, exp, node_id, *, goal=False):
        row = self.store.node(conn, exp, node_id, lock=True)
        if row["kind"] in ("goal", "intent", "fact") and self.store.managed_document(conn, exp, [node_id]):
            raise Conflict("protected managed record")
        if goal and row["kind"] != "goal":
            raise TaskNotFound("goal not found")
        if row["state"] == "origin" or row["kind"] == "finding":
            raise Conflict("protected node")
        return row

    @validate_call
    def create_node(self, task_id: PositiveID, body: NodeWrite, *, conn=None):
        if body.state == "origin" or body.kind == "finding":
            raise InvalidConfiguration("use the task or finding creation API")
        with self._write(task_id, conn) as (conn, exp):
            return self._insert(conn, exp, body)

    def _insert(self, conn, exp, body):
        payload = normalized_content(body.kind, body.payload, body.state, body.blocked_reason)
        row = self.store.insert_node(
            conn, exp, body.kind, body.state, payload, priority=body.priority,
            origin=body.origin, blocked_reason=body.blocked_reason, complete=body.state in FINISHED,
        )
        self.store.attach_anchors(conn, row["id"], body.anchor_asset_ids)
        return node_record(row)

    def _patch(self, conn, current, body):
        kind, old = current["kind"], current["state"]
        state = body.state or old
        if state not in STATES_BY_KIND[kind]:
            raise InvalidConfiguration("state is incompatible with node kind")
        if state != old and state not in TRANSITIONS.get(kind, {}).get(old, set()):
            raise Conflict("invalid node state transition")
        reason = body.blocked_reason
        if state == old and "blocked_reason" not in body.model_fields_set:
            reason = current["blocked_reason"]
        payload = current["payload"] if body.payload is None else body.payload
        normalized = normalized_content(kind, payload, state, reason)
        if body.payload is not None:
            payload = normalized
        current = self.store.update_node(conn, current["id"], state, payload, reason, state in FINISHED) or current
        self.store.attach_anchors(conn, current["id"], body.anchor_asset_ids)
        return node_record(current)

    @validate_call
    def update_node(self, task_id: PositiveID, node_id: PositiveID, body: NodePatch, *, conn=None):
        with self._write(task_id, conn) as (conn, exp):
            return self._patch(conn, self._editable(conn, exp, node_id), body)

    def _delete(self, task_id, node_id, *, goal=False):
        with self._write(task_id) as (conn, exp):
            self._editable(conn, exp, node_id, goal=goal)
            if self.store.referenced(conn, node_id):
                raise Conflict("node has anchors or historical references")
            self.store.delete_node(conn, node_id)

    @validate_call
    def delete_node(self, task_id: PositiveID, node_id: PositiveID):
        self._delete(task_id, node_id)

    @validate_call
    def list_goals(self, task_id: PositiveID):
        with self._read() as conn:
            exp = require_task(conn, task_id)["exploration_id"]
            return {"goals": [goal_response(row) for row in self.store.goals(conn, exp)]}

    @validate_call
    def add_goal(self, task_id: PositiveID, body: GoalWrite):
        with self._write(task_id) as (conn, exp):
            node = NodeWrite(kind="goal", state="open", payload=body.payload(), origin="human")
            row = self._insert(conn, exp, node)
            self.store.spawn_goal(conn, exp, row["id"])
            return goal_response(row)

    @validate_call
    def edit_goal(self, task_id: PositiveID, goal_id: PositiveID, body: GoalWrite):
        with self._write(task_id) as (conn, exp):
            row = self._editable(conn, exp, goal_id, goal=True)
            payload = row["payload"].copy()
            key = "summary" if "summary" in payload and "text" not in payload else "text"
            payload[key] = body.text
            payload.pop("vulnclass", None)
            if body.vulnclass:
                payload["vulnclass"] = body.vulnclass
            return goal_response(self._patch(conn, row, NodePatch(payload=payload)))

    @validate_call
    def delete_goal(self, task_id: PositiveID, goal_id: PositiveID):
        self._delete(task_id, goal_id, goal=True)
        return {"ok": True}

    @validate_call
    def add_anchor(self, task_id: PositiveID, node_id: PositiveID, asset_id: PositiveID):
        with self._write(task_id) as (conn, exp):
            self._editable(conn, exp, node_id)
            self.store.attach_anchors(conn, node_id, [asset_id])
            return {"node_id": node_id, "asset_id": asset_id}

    @validate_call
    def delete_anchor(self, task_id: PositiveID, node_id: PositiveID, asset_id: PositiveID):
        with self._write(task_id) as (conn, exp):
            self._editable(conn, exp, node_id)
            self.store.delete_anchor(conn, node_id, asset_id)

    @validate_call
    def record_activity(self, task_id: PositiveID, body: ActivityWrite):
        # 终态允许追加人工备注，不允许改写既有记录。
        with self.db.connect() as conn:
            exp = require_task(conn, task_id, lock=True)["exploration_id"]
            if body.node_id is not None:
                self.store.node(conn, exp, body.node_id, lock=True)
            return self.store.log_activity(conn, exp, "note", body.summary, node_id=body.node_id,
                                           detail=body.detail, is_error=body.is_error)

    @validate_call
    def create_session(self, task_id: PositiveID):
        with self._write(task_id) as (conn, exp):
            self.store.exploration(conn, task_id, lock=True)
            return self.store.create_session(conn, exp)

    @validate_call
    def exploration_graph(self, task_id: PositiveID):
        with self._read() as conn:
            current = self.store.exploration(conn, task_id)
            graph = self.store.exploration_graph(conn, current["id"])
            graph["nodes"] = [public_node(node_record(row)) for row in graph["nodes"]]
            return {"exploration": current, **graph}

    @validate_call
    def select_active_task(self, task: str | PositiveID):
        with self._read() as conn:
            current = self.store.find_task(conn, task)
            if not current:
                raise TaskNotFound("task not found")
            return current["id"]

    def _current(self, conn, task, active):
        if task not in ("", "active"):
            return self.store.find_task(conn, task)
        if active is not None and (row := self.store.find_task(conn, active)):
            return row
        return self.store.latest(conn)

    @validate_call
    def graph(self, task: str | PositiveID = "", *, active: PositiveID | None = None):
        with self._read() as conn:
            current = self._current(conn, task, active)
            if not current:
                return {"nodes": [], "edges": []}
            result = self.store.graph(conn, current, INHERITED)
            result["nodes"] = [public_node(node) for node in result.get("nodes", ())]
            return result

    @validate_call
    def nodes_page(self, task: str | PositiveID = "", page: int = 1, size: int = 20, kind: Description = "",
                   state: Description = "", q: Description = "", order: Literal["", "asc", "desc"] = "", *, active: PositiveID | None = None):
        kinds = filter_values(kind, STATES_BY_KIND, "kind")
        states = filter_values(state, set().union(*STATES_BY_KIND.values()), "state")
        page = max(1, min(page, MAX_ID))
        size = 20 if size <= 0 else min(size, 200)
        with self._read() as conn:
            current = self._current(conn, task, active)
            if not current:
                return {"items": [], "total": 0, "page": page, "size": size, "edges": [], "refs": {}}
            result = self.store.nodes_page(conn, current, page, size, kinds, states, q, order)
            result["items"] = [public_node(node) for node in result.get("items", ())]
            return result

    @validate_call
    def asset_references(self, task_id: PositiveID, asset_id: PositiveID):
        with self._read() as conn:
            current = require_task(conn, task_id)
            return self.store.asset_references(conn, current, asset_id, INHERITED)

    @validate_call
    def list_nodes(self, task_id: PositiveID, after_id: Cursor = 0, limit: Limit = 50):
        with self._read() as conn:
            exp = require_task(conn, task_id)["exploration_id"]
            rows = self.store.read_page(conn, "exploration_nodes", exp, after_id, limit)
            return [public_node(node_record(row)) for row in rows]

    @validate_call
    def list_edges(self, task_id: PositiveID, offset: Cursor = 0, limit: Limit = 50):
        with self._read() as conn:
            exp = require_task(conn, task_id)["exploration_id"]
            return self.store.list_edges(conn, exp, offset, limit)

    @validate_call
    def add_edge(self, task_id: PositiveID, body: EdgeWrite, *, conn=None):
        with self._write(task_id, conn) as (conn, exp):
            if self.store.managed_document(conn, exp, [body.src_id, body.dst_id]):
                raise Conflict("protected document relation")
            return self.store.add_edge(conn, exp, body)

    @validate_call
    def delete_edge(self, task_id: PositiveID, src_id: PositiveID, dst_id: PositiveID, rel: EdgeKind):
        with self._write(task_id) as (conn, exp):
            if self.store.managed_document(conn, exp, [src_id, dst_id]):
                raise Conflict("protected document relation")
            return self.store.delete_edge(conn, exp, src_id, dst_id, rel)

    @validate_call
    def list_anchors(self, task_id: PositiveID, node_id: PositiveID, after_id: Cursor = 0, limit: Limit = 50):
        with self._read() as conn:
            exp = require_task(conn, task_id)["exploration_id"]
            self.store.node(conn, exp, node_id)
            return self.store.list_anchors(conn, node_id, after_id, limit)

    @validate_call
    def coverage(self, task_id: PositiveID, after_id: Cursor = 0, limit: Limit = 50):
        with self._read() as conn:
            exp = require_task(conn, task_id)["exploration_id"]
            return self.store.coverage(conn, exp, task_id, after_id, limit)

    @validate_call
    def list_constraints(self, task_id: PositiveID, after_id: Cursor = 0, limit: Limit = 50):
        with self._read() as conn:
            exp = require_task(conn, task_id)["exploration_id"]
            return self.store.read_page(conn, "task_constraints", exp, after_id, limit)

    @validate_call
    def create_constraint(self, task_id: PositiveID, body: ConstraintWrite):
        with self._write(task_id) as (conn, exp):
            return self.store.create_constraint(conn, exp, body)

    @validate_call
    def update_constraint(self, task_id: PositiveID, constraint_id: PositiveID, body: ConstraintWrite):
        with self._write(task_id) as (conn, exp):
            return self.store.update_constraint(conn, exp, constraint_id, body)

    @validate_call
    def delete_constraint(self, task_id: PositiveID, constraint_id: PositiveID):
        with self._write(task_id) as (conn, exp):
            return self.store.delete_constraint(conn, exp, constraint_id)

    @validate_call
    def list_activity(self, task_id: PositiveID, after_id: Cursor = 0, limit: Limit = 50):
        with self._read() as conn:
            exp = require_task(conn, task_id)["exploration_id"]
            rows = self.store.read_page(conn, "activity", exp, after_id, limit)
            sensitive = {"material_goal", "material_goals_initialized", "material_plan",
                         "material_published", "material_result",
                         "document_published", "document_result"}
            return [{k: v for k, v in dict(row).items()
                     if not (row["kind"] in sensitive and k in ("metadata", "detail"))}
                    for row in rows]

    @validate_call
    def list_sessions(self, task_id: PositiveID, after_seq: Cursor = 0, limit: Limit = 50):
        with self._read() as conn:
            exp = require_task(conn, task_id)["exploration_id"]
            return self.store.list_sessions(conn, exp, after_seq, limit)

    @validate_call
    def sync_finding_in(self, conn, task_id: PositiveID, finding_id: PositiveID):
        """只从同一事务中已落库的业务记录构造节点，调用方不能指定节点状态。"""
        exp = require_task(conn, task_id, writable=True)["exploration_id"]
        row = self.store.finding(conn, task_id, finding_id)
        status = row["status"]
        if status in {"false_positive", "ignored", "duplicate"}:
            state = "dismissed"
        elif status in {"confirmed", "resolved", "fixed"} or row["verification_status"] == "verified":
            state = "confirmed"
        else:
            state = "candidate"
        payload = {key: row[key] for key in (
            "vulnclass", "severity", "status", "confidence", "trigger", "verification_status",
        )}
        payload.update(summary=row["name"], detail=row["summary"])
        if row["node_id"] is None:
            origin = "mock" if row["worker"] == "mock" else "manual"
            node = self.store.insert_node(conn, exp, "finding", state, payload, origin=origin)
            self.store.bind_finding(conn, finding_id, node["id"])
        else:
            node = self.store.node(conn, exp, row["node_id"], lock=True)
            if node["kind"] != "finding":
                raise Conflict("invalid finding reference")
            self.store.update_node(conn, node["id"], state, payload, None, False)
        self.store.attach_anchors(conn, node["id"], row["asset_ids"])
        return node["id"]


    @validate_call
    def finding_activity_in(self, conn, task_id: PositiveID, finding_id: PositiveID,
                            kind: Literal["finding_candidate", "finding_updated", "finding_evidence"],
                            snapshot_id: str | None = None, *, binding_id: PositiveID | None = None):
        """从业务记录读取审计字段，校验节点归属后写入相同事务。"""
        exp = require_task(conn, task_id, writable=True)["exploration_id"]
        finding = self.store.finding(conn, task_id, finding_id)
        node_id = finding["node_id"]
        if not node_id or self.store.node(conn, exp, node_id)["kind"] != "finding":
            raise Conflict("invalid finding reference")
        summary, detail = finding["name"], ""
        metadata = {"finding_id": finding_id}
        if kind == "finding_candidate":
            detail = finding["summary"]
            metadata["confidence"] = finding["confidence"]
        elif kind == "finding_updated":
            detail = finding["verification_note"]
            metadata["status"] = finding["status"]
        else:
            if binding_id is None:
                raise InvalidConfiguration("evidence binding required")
            binding = self.store.evidence_binding(conn, task_id, finding_id, binding_id)
            if snapshot_id != binding["snapshot_id"]:
                raise Conflict("evidence binding mismatch")
            summary = "Evidence bound to finding"
            metadata["snapshot_id"] = binding["snapshot_id"]
        self.store.log_activity(conn, exp, kind, summary, node_id=node_id, detail=detail, metadata=metadata)
