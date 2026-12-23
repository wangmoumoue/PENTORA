"""任务内的探索操作。带 _in 的方法沿用上层事务。"""

from datetime import datetime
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


def normalized_content(kind, payload, state, reason):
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
            return node_record(self.store.node(conn, exp, node_id))

    def _editable(self, conn, exp, node_id, *, goal=False):
        row = self.store.node(conn, exp, node_id, lock=True)
        if row["kind"] in ("intent", "fact") and self.store.managed_document(conn, exp, [node_id]):
            raise Conflict("protected document record")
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

    def goal_batch_in(self, conn, task_id, run_id, exp, source, input_id):
        """本运行的内部回执与整组开放目标必须完全对应，普通节点不能自证来源。"""
        current = self.store.exploration(conn, task_id, lock=True)
        if current["id"] != exp or current["status"] != "open":
            raise Conflict("invalid exploration")
        roots, rows, receipts = self.store.goal_batch(conn, exp)
        if len(roots) != 1:
            raise Conflict("invalid origin")
        root = roots[0]["id"]
        if not rows and not receipts:
            return root, (), None
        if len(receipts) != 1 or not 1 <= len(rows) <= 8:
            raise Conflict("existing_goals_review")
        meta = receipts[0]["metadata"]
        ids = [r["id"] for r in rows]
        if (meta.get("task_id") != task_id or meta.get("run_id") != run_id
                or meta.get("source") != source or meta.get("input_id") != input_id
                or meta.get("origin_id") != root or meta.get("ids") != ids
                or meta.get("versions") != [r["content_version"] for r in rows]
                or meta.get("digest") != self._goal_digest(rows)
                or not meta.get("request_id")
                or self.store.spawned_goals(conn, exp, root, ids) != ids):
            raise Conflict("existing_goals_review")
        for ordinal, row in enumerate(rows, 1):
            payload = row["payload"]
            if (row["state"] != "open" or row["origin"] != ("mock" if source == "mock" else "goals")
                    or payload["ordinal"] != ordinal or payload["run_id"] != run_id
                    or payload["request_id"] != meta["request_id"] or payload["source"] != source):
                raise Conflict("existing_goals_review")
        return root, tuple(rows), meta

    @staticmethod
    def _goal_digest(rows):
        import json
        from hashlib import sha256
        data = json.dumps([r["payload"] for r in rows], sort_keys=True, ensure_ascii=False)
        return sha256(data.encode()).hexdigest()

    def initialize_goals_in(self, conn, task_id, run_id, exp, source, input_id, root, items,
                            request_id, version, usage):
        """沿用上层运行事务。失败由调用方整批回滚，禁止借用人工新增入口。"""
        if source not in ("mock", "openai") or not 1 <= len(items) <= 8:
            raise InvalidConfiguration("invalid goal batch")
        with self._write(task_id, conn) as (_, actual):
            if actual != exp:
                raise Conflict("wrong exploration")
            current, existing, _ = self.goal_batch_in(conn, task_id, run_id, exp, source, input_id)
            if current != root or existing:
                raise Conflict("existing_goals_review")
            nodes = []
            for ordinal, item in enumerate(items, 1):
                goal = GoalWrite(text=item["text"], vulnclass=item["vulnclass"])
                payload = dict(goal.payload(), ordinal=ordinal, category=item["category"],
                               source=source, run_id=run_id, request_id=request_id, template_version=version)
                nodes.append(NodeWrite(kind="goal", state="open", payload=payload,
                                       origin="mock" if source == "mock" else "goals"))
            rows = []
            for node in nodes:
                row = self._insert(conn, exp, node)
                rows.append(row)
                self.add_edge(task_id, EdgeWrite(src_id=root, dst_id=row["id"], rel="spawns"), conn=conn)
            meta = dict(task_id=task_id, run_id=run_id, source=source, input_id=input_id,
                        origin_id=root, ids=[row["id"] for row in rows], template_version=version,
                        versions=[row["content_version"] for row in rows], digest=self._goal_digest(rows),
                        request_id=request_id, usage=usage)
            self.store.log_activity(conn, exp, "goals_initialized", "目标初始化已提交", metadata=meta)
            _, saved, receipt = self.goal_batch_in(conn, task_id, run_id, exp, source, input_id)
            if receipt != meta:
                raise Conflict("goal receipt mismatch")
            return saved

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
            graph["nodes"] = [node_record(row) for row in graph["nodes"]]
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
            return self.store.graph(conn, current, INHERITED)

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
            return self.store.nodes_page(conn, current, page, size, kinds, states, q, order)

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
            return [node_record(row) for row in rows]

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
            return self.store.read_page(conn, "activity", exp, after_id, limit)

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

    def planning_snapshot_in(self, conn, identity):
        """只接受同一运行的内部回执，逐项检查节点、内容版本及完整关联。"""
        exp = identity["exploration_id"]
        task = require_task(conn, identity["task_id"], writable=True)
        if task["exploration_id"] != exp or task["status"] != "running":
            raise Conflict("inactive document task")
        logs, progress, rows, edges = self.store.planning_rows(conn, exp)
        if len(logs) > 64 or len(rows) > 6:
            raise Conflict("document history overflow")
        nodes = {row["id"]: row for row in rows}
        plans, published, results = [], {}, {}
        expected, marker = set(), False
        for log in logs:
            meta, kind = log["metadata"], log["kind"]
            if meta["identity"] != identity:
                raise Conflict("foreign document receipt")
            if kind == "document_plan":
                if meta["round"] != len(plans)+1:
                    raise Conflict("invalid planning sequence")
                plans.append((log["id"], meta))
                continue
            if kind == "document_marker":
                if marker:
                    raise Conflict("duplicate marker")
                marker = True
                continue
            node = nodes.pop(log["node_id"], None)
            item = meta["item"]
            if (not node or node["origin"] != "mock" or node["payload"] != meta["payload"]
                    or node["payload"]["key"] != item):
                raise Conflict("invalid document node")
            if kind == "document_published":
                if item in published or node["kind"] != "intent":
                    raise Conflict("invalid publication")
                published[item] = node
                expected.add((node["payload"]["goal_id"], "spawns", node["id"]))
                for parent in node["payload"]["parents"]:
                    expected.add((parent, "derived_from", node["id"]))
            else:
                if (item in results or item not in published or node["kind"] != "fact"
                        or node["state"] != "confirmed" or node["content_version"] != 0
                        or node["payload"]["intent_id"] != published[item]["id"]):
                    raise Conflict("invalid document result")
                results[item] = node
                expected.add((published[item]["id"], "yields", node["id"]))
        if nodes or expected != edges:
            raise Conflict("invalid document graph")
        work = []
        for item, node in published.items():
            state, version = ("done", 2) if item in results else ("open", 0)
            if (node["state"], node["content_version"]) != (state, version):
                raise Conflict("unconfirmed work")
            work.append(node["id"])
        if work != [i for _, m in plans for i in m["ids"]]:
            raise Conflict("invalid batch")
        last = plans[-1][1] if plans else None
        if last and last["kind"] != "finish":
            if (not progress or any(progress[k] != last[k] for k in ("state", "reason", "fingerprint", "failures"))
                    or progress["next_check_at"] != (datetime.fromisoformat(last["next"]) if last["next"] else None)):
                raise Conflict("invalid progress")
        elif progress:
            raise Conflict("unexpected progress")
        return plans, published, results, marker

    def commit_plan_in(self, conn, meta, items):
        """整批写入沿用当前运行的连接。调用者已经锁定任务并核验目标。"""
        identity = meta["identity"]
        exp = identity["exploration_id"]
        plans, published, _, _ = self.planning_snapshot_in(conn, identity)
        if plans and plans[-1][1]["decision_id"] == meta["decision_id"]:
            if {**plans[-1][1], "ids": []} != meta:
                raise Conflict("conflicting replay")
            return
        if (len(plans)+1 != meta["round"] or bool(items) != (meta["kind"] == "dispatch")
                or len(items) > 3 or any(m["decision_id"] == meta["decision_id"] for _, m in plans)):
            raise Conflict("stale plan")
        ids = []
        for payload in items:
            key = payload["key"]
            if key in published:
                raise Conflict("duplicate work")
            node = self._insert(conn, exp, NodeWrite(kind="intent", state="open", origin="mock", payload=payload))
            published[key] = node
            ids.append(node["id"])
            self.store.add_edge(conn, exp, EdgeWrite(src_id=payload["goal_id"], rel="spawns", dst_id=node["id"]))
            for parent in payload["parents"]:
                self.store.add_edge(conn, exp, EdgeWrite(src_id=parent, rel="derived_from", dst_id=node["id"]))
            self.store.log_activity(conn, exp, "document_published", "合成文档工作登记", node_id=node["id"],
                                    metadata=dict(identity=identity, item=key, payload=payload))
        self.store.log_activity(conn, exp, "document_plan", "文档规划决定", metadata=dict(meta, ids=ids))
        self.store.save_progress(conn, exp, meta)

    def record_document_result_in(self, conn, identity, intent, result, *, receipt=None):
        exp = identity["exploration_id"]
        key = intent["payload"]["key"]
        plans, published, _, _ = self.planning_snapshot_in(conn, identity)
        current = self.store.node(conn, exp, intent["id"], lock=True)
        if (not plans or intent["id"] not in plans[-1][1]["ids"] or published.get(key) != intent
                or current["state"] != "open"):
            raise Conflict("invalid document work")
        running = self._patch(conn, current, NodePatch(state="running"))
        payload = dict(key=key, intent_id=intent["id"], source="mock", result=result,
                       run_id=identity["run_id"])
        if (intent["payload"]["version"] == "document-v2") != (receipt is not None):
            raise Conflict("document receipt version")
        anchors = [receipt["asset"]] if receipt else []
        fact = self._insert(conn, exp, NodeWrite(kind="fact", state="confirmed", origin="mock",
                                                 payload=payload, anchor_asset_ids=anchors))
        self.store.add_edge(conn, exp, EdgeWrite(src_id=intent["id"], rel="yields", dst_id=fact["id"]))
        self._patch(conn, running, NodePatch(state="done"))
        metadata = dict(identity=identity, item=key, payload=payload)
        if receipt:
            metadata["receipt"] = receipt
        self.store.log_activity(conn, exp, "document_result", "合成文档核对结果", node_id=fact["id"],
                                metadata=metadata)
        return fact["id"]

    def document_receipt_in(self, conn, identity, fact_id):
        # 调用方已在当前运行事务中核对完整发布记录与边集。
        rows = self.store.document_receipt(conn, identity["exploration_id"], identity["task_id"], fact_id)
        if len(rows) != 1 or not rows[0]["receipt"]:
            raise Conflict("missing document receipt")
        return rows[0]

    def document_marker_in(self, conn, identity):
        if not self.planning_snapshot_in(conn, identity)[3]:
            self.store.log_activity(conn, identity["exploration_id"], "document_marker",
                                    "本地样本文档版本已核对", metadata=dict(identity=identity))
