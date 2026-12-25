"""ARTEX 风格持久化：使用现有 exploration_nodes/edges/activity，不新增表。"""

from __future__ import annotations

from datetime import datetime, timezone
import secrets

from pentora.agent.artex.models import (
    FactView,
    GoalView,
    IntentView,
    PlannerDraft,
    WorkerInput,
)


class ArtexError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class ArtexRepository:
    """Goal/Intent/Fact 的数据库读写与 claim 原子操作。"""

    def __init__(self, database, store, task_id: int, exploration_id: int, run_id: int):
        self.database = database
        self.store = store
        self.task_id = task_id
        self.exploration_id = exploration_id
        self.run_id = run_id

    # ---- 读取 ----

    def _snapshot_conn(self, conn):
        goals = conn.execute(
            "SELECT id,state,payload FROM exploration_nodes "
            "WHERE exploration_id=%s AND kind='goal' ORDER BY id",
            (self.exploration_id,),
        ).fetchall()
        intents = conn.execute(
            "SELECT id,state,payload,priority,blocked_reason FROM exploration_nodes "
            "WHERE exploration_id=%s AND kind='intent' ORDER BY id",
            (self.exploration_id,),
        ).fetchall()
        facts = conn.execute(
            "SELECT id,state,payload FROM exploration_nodes "
            "WHERE exploration_id=%s AND kind='fact' AND state='confirmed' ORDER BY id DESC LIMIT 50",
            (self.exploration_id,),
        ).fetchall()
        g = tuple(GoalView(r["id"], str(r["payload"].get("text", "")), r["state"]) for r in goals)
        i = tuple(IntentView(r["id"], str(r["payload"].get("summary", "")), r["state"], r["priority"],
                             str(r.get("blocked_reason") or ""),
                             str(r["payload"].get("not_before", ""))) for r in intents)
        f = tuple(FactView(r["id"], str(r["payload"].get("summary", "")),
                           str(r["payload"].get("source", "")), r["state"],
                           str(r["payload"].get("provenance", "")),
                           str(r["payload"].get("confidence", "")),
                           r["payload"].get("intent_id"),
                           str(r["payload"].get("outcome", "")),
                           str(r["payload"].get("revisit_condition", "")),
                           str(r["payload"].get("evidence", ""))) for r in facts)
        return g, i, f

    def snapshot(self):
        with self.database.connect() as conn:
            return self._snapshot_conn(conn)

    # ---- Planner 写 ----

    def _commit_plan_progress(self, conn, progress):
        if progress is None:
            return
        round_no, turn_no, state, reason, failures, next_check = progress
        if state == "waiting" and next_check is None:
            next_check = getattr(self, "last_wait_until", None)
        goals, intents, facts = self._snapshot_conn(conn)
        fp = self._planning_fingerprint_conn(conn, goals, intents, facts)
        self._log_progress(conn, round_no, turn_no, goals, intents, facts, fp)
        conn.execute(
            "INSERT INTO planner_progress(exploration_id,state,reason,fingerprint,failures,next_check_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,now()) ON CONFLICT (exploration_id) DO UPDATE SET "
            "state=EXCLUDED.state, reason=EXCLUDED.reason, fingerprint=EXCLUDED.fingerprint, "
            "failures=EXCLUDED.failures, next_check_at=EXCLUDED.next_check_at, updated_at=now()",
            (self.exploration_id, state, reason, fp, failures, next_check),
        )
        self.last_progress_fingerprint = fp

    def apply_plan(self, draft: PlannerDraft, todos=None, progress=None):
        with self.database.connect() as conn:
            if draft.decision == "review":
                self.store.log_activity(
                    conn, self.exploration_id, "planning_review",
                    "Planner 请求人工复核", metadata={"reason": draft.reason, "run_id": self.run_id},
                )
                if todos is not None:
                    self._log_todos(conn, todos)
                self._commit_plan_progress(conn, progress)
                return 0, 0
            if draft.decision == "wait":
                self._record_wait(conn, draft.wait)
                if todos is not None:
                    self._log_todos(conn, todos)
                self._commit_plan_progress(conn, progress)
                return 0, 0
            intents = 0
            proofs = 0
            for item in draft.intents:
                if self._add_intent(conn, item) is not None:
                    intents += 1
            for proof in draft.proofs:
                if self._prove_goal(conn, proof.goal_id, proof.evidence_id, proof.reason):
                    proofs += 1
            self.store.log_activity(
                conn, self.exploration_id, "planner_round", "Planner 轮次已提交",
                metadata={"run_id": self.run_id, "intents": intents, "proofs": proofs,
                          "reason": draft.reason},
            )
            if todos is not None:
                self._log_todos(conn, todos)
            self._commit_plan_progress(conn, progress)
            return intents, proofs

    def _planning_fingerprint_conn(self, conn, goals, intents, facts):
        import hashlib
        import json
        body = {
            "goals": [(g.node_id, g.state, g.text) for g in goals],
            "intents": [(i.node_id, i.state, i.summary, i.priority, i.blocked_reason, i.not_before)
                        for i in intents],
            "facts": [(f.node_id, f.state, f.summary, f.provenance, f.confidence, f.intent_id,
                       f.outcome, f.revisit_condition, f.evidence) for f in facts],
            "task": self._task_context_conn(conn),
        }
        return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def _planning_fingerprint(self, goals, intents, facts):
        with self.database.connect() as conn:
            return self._planning_fingerprint_conn(conn, goals, intents, facts)

    def _log_progress(self, conn, round_no, turn_no, goals, intents, facts, fingerprint):
        self.store.log_activity(
            conn, self.exploration_id, "planning_progress", "Planner 轮次进度",
            metadata={"run_id": self.run_id, "round": round_no, "turn": turn_no,
                      "fingerprint": fingerprint, "goal_count": len(goals),
                      "open_goals": sum(1 for g in goals if g.state == "open"),
                      "intent_count": len(intents), "fact_count": len(facts)},
        )

    def record_progress(self, round_no: int, turn_no: int, goals, intents, facts):
        with self.database.connect() as conn:
            fingerprint = self._planning_fingerprint_conn(conn, goals, intents, facts)
            self._log_progress(conn, round_no, turn_no, goals, intents, facts, fingerprint)
        return fingerprint

    def planning_fingerprint(self):
        goals, intents, facts = self.snapshot()
        return self._planning_fingerprint(goals, intents, facts)

    def get_planner_progress(self):
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT state,reason,fingerprint,failures,next_check_at,updated_at "
                "FROM planner_progress WHERE exploration_id=%s", (self.exploration_id,)
            ).fetchone()
        if not row:
            return None
        data = dict(row)
        for key in ("next_check_at", "updated_at"):
            if hasattr(data.get(key), "isoformat"):
                data[key] = data[key].isoformat()
        return data

    def set_planner_progress(self, state: str, reason: str, fingerprint: str = "",
                             failures: int = 0, next_check_at=None):
        if state not in ("active", "waiting", "stalled", "needs_attention", "retrying"):
            raise ArtexError("invalid_planner_progress")
        with self.database.connect() as conn:
            conn.execute(
                "INSERT INTO planner_progress(exploration_id,state,reason,fingerprint,failures,next_check_at,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,now()) ON CONFLICT (exploration_id) DO UPDATE SET "
                "state=EXCLUDED.state, reason=EXCLUDED.reason, fingerprint=EXCLUDED.fingerprint, "
                "failures=EXCLUDED.failures, next_check_at=EXCLUDED.next_check_at, updated_at=now()",
                (self.exploration_id, state, reason, fingerprint or "", failures, next_check_at),
            )

    def _add_intent(self, conn, item):
        payload = {
            "summary": item.summary,
            "priority": item.priority,
            "parent_ids": list(item.parent_ids),
            "asset_ids": list(item.asset_ids),
        }
        active = conn.execute(
            "SELECT payload FROM exploration_nodes WHERE exploration_id=%s AND kind='intent' "
            "AND state IN ('open','running','paused','blocked')",
            (self.exploration_id,),
        ).fetchall()
        if any(dict(r["payload"]) == payload for r in active):
            # 已有同类活跃工作，不因模型重复提交而制造新的 Intent 或进度。
            return None
        row = self.store.insert_node(
            conn, self.exploration_id, "intent", "open", payload,
            priority=item.priority, origin="planner",
        )
        for parent_id in item.parent_ids:
            parent = conn.execute(
                "SELECT id,kind,state FROM exploration_nodes WHERE exploration_id=%s AND id=%s",
                (self.exploration_id, parent_id),
            ).fetchone()
            if (parent is None
                    or parent["kind"] not in ("fact", "finding")
                    or parent["state"] in ("dismissed", "deleted")):
                raise ArtexError("invalid_parent")
            self._edge(conn, parent_id, "derived_from", row["id"])
        if not item.parent_ids:
            origin = conn.execute(
                "SELECT id FROM exploration_nodes WHERE exploration_id=%s "
                "AND kind='fact' AND state='origin' ORDER BY id LIMIT 1",
                (self.exploration_id,),
            ).fetchone()
            if origin:
                self._edge(conn, origin["id"], "derived_from", row["id"])
        self.store.log_activity(
            conn, self.exploration_id, "intent_created", "Planner 新增 Intent",
            node_id=row["id"], metadata={"run_id": self.run_id, "summary": item.summary},
        )
        return row["id"]

    @staticmethod
    def _wait_prerequisite(row, now):
        """返回 (是否仍是有效等待条件, 未来到期时间)。注册与解除共用同一语义。"""
        from datetime import datetime, timezone
        kind, state = row["kind"], row["state"]
        blocked = (row["blocked_reason"] or "").strip()
        payload = row["payload"] or {}
        if kind == "intent" and state == "paused":
            return True, None
        if kind == "intent" and state == "blocked" and blocked:
            return True, None
        if kind == "intent" and state == "open":
            raw = payload.get("not_before")
            if not raw:
                return False, None
            # ARTEX 规范化后必须同时有带时区时间与派生整数 Unix 时间戳。
            if "not_before_unix" not in payload:
                return False, None
            value = payload.get("not_before_unix")
            if isinstance(value, bool) or not isinstance(value, int):
                return False, None
            try:
                due = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except ValueError:
                return False, None
            if due.tzinfo is None or due.utcoffset() is None:
                return False, None
            expected = int(due.timestamp()) + (1 if due.microsecond else 0)
            if value != expected:
                return False, None
            if due <= now:
                return False, None
            return True, due
        if (kind == "fact" and state == "confirmed"
                and payload.get("outcome") == "blocked"
                and str(payload.get("revisit_condition", "")).strip()
                and str(payload.get("evidence", "")).strip()):
            return True, None
        return False, None

    def _record_wait(self, conn, wait):
        from datetime import datetime, timedelta, timezone
        if not wait.prerequisite_ids or not wait.reason.strip() or len(wait.prerequisite_ids) > 32:
            raise ArtexError("invalid_wait")
        ids = list(wait.prerequisite_ids)
        if len(set(ids)) != len(ids) or any(i <= 0 for i in ids):
            raise ArtexError("invalid_wait")
        now = datetime.now(timezone.utc)
        next_check = now + timedelta(minutes=10)
        rows = conn.execute(
            "SELECT id,kind,state,blocked_reason,payload FROM exploration_nodes "
            "WHERE exploration_id=%s AND id=ANY(%s::bigint[])",
            (self.exploration_id, ids),
        ).fetchall()
        found = {r["id"]: r for r in rows}
        if len(found) != len(ids):
            raise ArtexError("invalid_wait")
        for pid in ids:
            valid, due = self._wait_prerequisite(found[pid], now)
            if not valid:
                raise ArtexError("invalid_wait")
            if due is not None and due < next_check:
                next_check = due
        self.last_wait_until = next_check
        self.store.log_activity(
            conn, self.exploration_id, "planning_wait", "Planner 登记等待",
            metadata={"run_id": self.run_id, "prerequisite_ids": ids,
                      "reason": wait.reason, "next_check_at": next_check.isoformat()},
        )

    def prove_goal(self, goal_id: int, evidence_id: int, reason: str):
        with self.database.connect() as conn:
            return self._prove_goal(conn, goal_id, evidence_id, reason)

    def _prove_goal(self, conn, goal_id, evidence_id, reason):
        goal = conn.execute(
            "SELECT id,kind,state FROM exploration_nodes WHERE exploration_id=%s AND id=%s FOR UPDATE",
            (self.exploration_id, goal_id),
        ).fetchone()
        if goal is None or goal["kind"] != "goal" or goal["state"] not in ("open", "met"):
            raise ArtexError("invalid_goal")
        evidence = conn.execute(
            "SELECT id,kind,state,payload FROM exploration_nodes WHERE exploration_id=%s AND id=%s FOR UPDATE",
            (self.exploration_id, evidence_id),
        ).fetchone()
        if evidence is None or evidence["kind"] not in ("fact", "finding") or evidence["state"] == "dismissed":
            raise ArtexError("invalid_evidence")
        evidence_payload = evidence["payload"] or {}
        activity_id = evidence_payload.get("provenance_activity_id")
        if (evidence_payload.get("provenance") != "observed"
                or evidence_payload.get("confidence") != "observed"
                or type(activity_id) is not int or activity_id <= 0
                or evidence_payload.get("source") not in ("local", "mock", "tool_output")):
            raise ArtexError("unverified_evidence")
        activity = conn.execute(
            "SELECT id,node_id,kind,is_error FROM activity WHERE exploration_id=%s AND id=%s",
            (self.exploration_id, activity_id),
        ).fetchone()
        if (activity is None or activity["kind"] != "worker_observation" or activity["is_error"]):
            raise ArtexError("unverified_evidence")
        fact_intent = evidence_payload.get("intent_id")
        if fact_intent is not None and activity["node_id"] != fact_intent:
            raise ArtexError("unverified_evidence")
        existing = conn.execute(
            "SELECT 1 FROM exploration_edges WHERE exploration_id=%s AND src_id=%s AND rel='proves' AND dst_id=%s",
            (self.exploration_id, evidence_id, goal_id),
        ).fetchone()
        if existing:
            if goal["state"] == "met":
                return False
            raise ArtexError("conflicting_proof")
        self._edge(conn, evidence_id, "proves", goal_id)
        updated = conn.execute(
            "UPDATE exploration_nodes SET state='met', completed_at=COALESCE(completed_at, now()), "
            "content_version=content_version+1 WHERE id=%s AND state='open' RETURNING id",
            (goal_id,),
        ).fetchone()
        if updated is None:
            raise ArtexError("conflicting_proof")
        self.store.log_activity(
            conn, self.exploration_id, "goal_proof", "目标由证据证明",
            node_id=goal_id,
            metadata={"goal_id": goal_id, "evidence_id": evidence_id, "reason": reason,
                      "run_id": self.run_id},
        )
        return True

    def goals_met(self) -> bool:
        with self.database.connect() as conn:
            rows = conn.execute(
                """SELECT g.id, g.state,
                          EXISTS (
                            SELECT 1 FROM exploration_edges e
                            JOIN exploration_nodes ev ON ev.id=e.src_id AND ev.exploration_id=e.exploration_id
                            WHERE e.exploration_id=%s AND e.rel='proves' AND e.dst_id=g.id
                              AND ev.state NOT IN ('dismissed','deleted')
                              AND ev.payload->>'provenance'='observed'
                              AND ev.payload->>'confidence'='observed'
                              AND ev.payload->>'source' IN ('local','mock','tool_output')
                              AND ev.payload->>'provenance_activity_id' ~ '^[0-9]+$'
                              AND EXISTS (
                                SELECT 1 FROM activity a
                                WHERE a.exploration_id=e.exploration_id
                                  AND a.id=(ev.payload->>'provenance_activity_id')::bigint
                                  AND a.kind='worker_observation' AND NOT a.is_error
                                  AND (ev.payload->>'intent_id' IS NULL
                                       OR a.node_id=(ev.payload->>'intent_id')::bigint)
                              )
                          ) AS proved
                   FROM exploration_nodes g
                   WHERE g.exploration_id=%s AND g.kind='goal' ORDER BY g.id""",
                (self.exploration_id, self.exploration_id),
            ).fetchall()
        if not rows:
            return False
        return all(r["state"] == "met" and r["proved"] for r in rows)

    def _edge(self, conn, src, rel, dst):
        conn.execute(
            "INSERT INTO exploration_edges(exploration_id,src_id,dst_id,rel) VALUES (%s,%s,%s,%s)",
            (self.exploration_id, src, dst, rel),
        )

    # ---- Worker claim/settle ----

    def steer_updates(self, intent_id: int, after_id: int = 0):
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT id,metadata FROM activity WHERE exploration_id=%s AND kind='steer_work' "
                "AND node_id=%s AND id>%s ORDER BY id", (self.exploration_id, intent_id, after_id)
            ).fetchall()
        return [{"id": r["id"], "message": str((r["metadata"] or {}).get("message", ""))}
                for r in rows if (r["metadata"] or {}).get("message")]

    def steer_messages(self, intent_id: int):
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT metadata FROM activity WHERE exploration_id=%s AND kind='steer_work' "
                "AND node_id=%s ORDER BY id", (self.exploration_id, intent_id)
            ).fetchall()
        return [str((r["metadata"] or {}).get("message", "")) for r in rows
                if (r["metadata"] or {}).get("message")]

    def record_tool_call(self, intent_id: int, result):
        import hashlib
        import json
        digest = hashlib.sha256(json.dumps(result.output, ensure_ascii=False,
                                            sort_keys=True, default=str).encode()).hexdigest()
        with self.database.connect() as conn:
            self.store.log_activity(
                conn, self.exploration_id, "worker_tool_call", "Worker 工具调用",
                node_id=intent_id,
                metadata={"run_id": self.run_id, "intent_id": intent_id,
                          "call_id": result.call_id, "name": result.name,
                          "status": result.status, "error": result.error,
                          "output_digest": digest},
            )

    def record_observation(self, intent_id: int, request: str, observation, token: str | None = None):
        with self.database.connect() as conn:
            if token is not None:
                row = conn.execute(
                    "SELECT id FROM exploration_nodes WHERE exploration_id=%s AND id=%s "
                    "AND kind='intent' AND state='running' AND unclaim_token=%s",
                    (self.exploration_id, intent_id, token)
                ).fetchone()
                if row is None:
                    raise ArtexError("claim_lost")
            row = self.store.log_activity(
                conn, self.exploration_id, "worker_observation", "Worker 观察记录",
                node_id=intent_id,
                metadata={"run_id": self.run_id, "intent_id": intent_id,
                          "request": request, "observation": observation},
            )
            return row["id"]

    def observations(self, intent_id: int):
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT id,metadata FROM activity WHERE exploration_id=%s AND kind='worker_observation' "
                "AND metadata->>'intent_id' = %s ORDER BY id",
                (self.exploration_id, str(intent_id)),
            ).fetchall()
        return [{"activity_id": r["id"], "request": r["metadata"].get("request", ""),
                 "observation": r["metadata"].get("observation")} for r in rows]

    def context_for_intent(self, intent_id: int):
        with self.database.connect() as conn:
            intent = conn.execute(
                "SELECT id,payload FROM exploration_nodes WHERE exploration_id=%s AND id=%s "
                "AND kind='intent'", (self.exploration_id, intent_id)
            ).fetchone()
            parent_ids = list((intent["payload"] if intent else {}).get("parent_ids", []))
            parents = []
            if parent_ids:
                rows = conn.execute(
                    "SELECT id,kind,state,payload FROM exploration_nodes WHERE exploration_id=%s "
                    "AND id=ANY(%s::bigint[]) ORDER BY id",
                    (self.exploration_id, parent_ids),
                ).fetchall()
                for r in rows:
                    p = r["payload"] or {}
                    parents.append({"id": r["id"], "kind": r["kind"], "state": r["state"],
                                    "summary": p.get("summary") or p.get("text") or "",
                                    "payload": p})
            facts = conn.execute(
                "SELECT id,payload FROM exploration_nodes WHERE exploration_id=%s AND kind='fact' "
                "AND state='confirmed' AND payload->>'provenance'='observed' ORDER BY id DESC LIMIT 20",
                (self.exploration_id,),
            ).fetchall()
        return {"parents": parents, "task": self.task_context(),
                "facts": [{"fact_id": r["id"], "summary": (r["payload"] or {}).get("summary", "")}
                          for r in facts]}

    def wait_satisfied(self, ids) -> bool:
        if not ids:
            return False
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT id,kind,state,blocked_reason,payload FROM exploration_nodes "
                "WHERE exploration_id=%s AND id=ANY(%s::bigint[])",
                (self.exploration_id, list(ids))
            ).fetchall()
        found = {r["id"]: r for r in rows}
        if len(found) != len(set(ids)):
            return True
        # 只要任一前置条件已不再成立，就解除等待；与注册使用同一判定语义。
        return any(not self._wait_prerequisite(found[i], now)[0] for i in ids)

    def abandon_goal(self, goal_id: int, reason: str = ""):
        with self.database.connect() as conn:
            cur = conn.execute(
                "UPDATE exploration_nodes SET state='abandoned', content_version=content_version+1 "
                "WHERE exploration_id=%s AND id=%s AND kind='goal' AND state='open'",
                (self.exploration_id, goal_id),
            )
            if cur.rowcount != 1:
                return False
            self.store.log_activity(conn, self.exploration_id, "goal_abandoned", "Goal 被人工废弃",
                                    node_id=goal_id, metadata={"run_id": self.run_id, "reason": reason})
            return True

    def steer_intent(self, intent_id: int, message: str) -> bool:
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT id FROM exploration_nodes WHERE exploration_id=%s AND id=%s AND kind='intent'",
                (self.exploration_id, intent_id)
            ).fetchone()
            if row is None:
                return False
            self.store.log_activity(conn, self.exploration_id, "steer_work", "人工引导工作",
                                    node_id=intent_id, metadata={"run_id": self.run_id,
                                                                  "message": message})
            return True

    def kill_intent(self, intent_id: int, reason: str = "") -> bool:
        with self.database.connect() as conn:
            cur = conn.execute(
                "UPDATE exploration_nodes SET state='stopped', blocked_reason=NULL, owner=NULL, "
                "unclaim_token=NULL, completed_at=COALESCE(completed_at, now()), "
                "content_version=content_version+1 "
                "WHERE exploration_id=%s AND id=%s AND kind='intent' "
                "AND state IN ('open','running','paused','blocked')",
                (self.exploration_id, intent_id),
            )
            if cur.rowcount != 1:
                return False
            self.store.log_activity(conn, self.exploration_id, "kill_work", "人工停止工作",
                                    node_id=intent_id, metadata={"run_id": self.run_id, "reason": reason})
            return True

    @staticmethod
    def _scope_row_covers(existing, candidate):
        """ARTEX scopeRowCovers 等价：已声明范围是否覆盖候选范围。"""
        import ipaddress
        ek, ck = existing["kind"], candidate["kind"]
        ed, cd = existing["domain"] or "", candidate["domain"] or ""
        if ck in ("root_domain", "subdomain"):
            if not ed or not cd:
                return False
            if ek == "root_domain":
                return cd == ed or cd.endswith("." + ed)
            if ek == "subdomain":
                return cd == ed
            return False
        if ck in ("ip", "cidr"):
            en, cn = existing["net"], candidate["net"]
            if not en or not cn:
                return False
            try:
                e = ipaddress.ip_network(str(en))
                c = ipaddress.ip_network(str(cn))
            except ValueError:
                return False
            return e.version == c.version and e.prefixlen <= c.prefixlen and c.subnet_of(e)
        return ek == ck and str(existing["value"] or "").lower() == str(candidate["value"] or "").lower()

    def add_goal_scopes(self, scopes):
        """登记 GoalAgent 提取的资产范围提议：source=agent、approved=False，绝不自动扩权。"""
        from pentora.graphs.asset.models import ScopeWrite
        from pentora.graphs.asset.scope import ScopeStore
        store = ScopeStore(self.database, company=False)
        added, skipped = [], []
        with self.database.connect() as conn:
            existing_rows = conn.execute(
                "SELECT id,kind,company_id,domain,net::text AS net,value,source FROM task_scope "
                "WHERE task_id=%s", (self.task_id,)
            ).fetchall()
            existing_ids = {r["id"] for r in existing_rows}
            declared = [r for r in existing_rows if r["source"] != "auto"]
            for kind, value, reason in scopes:
                try:
                    row = store.save_in(
                        conn, self.task_id,
                        ScopeWrite(kind=str(kind), value=str(value), reason=str(reason or "")),
                        source="agent", approved_by_operator=False,
                    )
                    if row["id"] not in existing_ids:
                        # 新建 agent scope：按 ARTEX isScopeExpansion 计算 expanded。
                        expanded = bool(declared) and not any(
                            self._scope_row_covers(r, row) for r in declared)
                        conn.execute("UPDATE task_scope SET expanded=%s WHERE id=%s",
                                     (expanded, row["id"]))
                        added.append(row["id"])
                except Exception:
                    skipped.append({"kind": str(kind), "value": str(value)})
            if added or skipped:
                self.store.log_activity(
                    conn, self.exploration_id, "goals_scope_proposals", "Goals 提议资产范围",
                    metadata={"run_id": self.run_id, "scope_ids": added, "skipped": skipped,
                              "approved_by_operator": False},
                )
        return tuple(added)

    def add_goal_constraints(self, constraints):
        """持久化 GoalsAgent 提取的 allow/deny 约束；按 kind+text 去重。"""
        added = []
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT kind,text FROM task_constraints WHERE exploration_id=%s",
                (self.exploration_id,)
            ).fetchall()
            seen = {(r["kind"], r["text"]) for r in rows}
            for kind, text in constraints:
                kind = str(kind)
                text = str(text).strip()
                if kind not in ("allow", "deny") or not text or len(text) > 500:
                    raise ArtexError("invalid_constraint")
                if (kind, text) in seen:
                    continue
                row = conn.execute(
                    "INSERT INTO task_constraints(exploration_id,kind,text,origin) "
                    "VALUES (%s,%s,%s,'goals') RETURNING id",
                    (self.exploration_id, kind, text),
                ).fetchone()
                seen.add((kind, text))
                added.append(row["id"])
            if added:
                self.store.log_activity(
                    conn, self.exploration_id, "goals_constraints", "Goals 提取操作约束",
                    metadata={"run_id": self.run_id, "constraint_ids": added},
                )
        return tuple(added)

    def goals_were_initialized(self) -> bool:
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM activity WHERE exploration_id=%s "
                "AND kind IN ('goals_initialized','goals_fallback') LIMIT 1",
                (self.exploration_id,)
            ).fetchone()
        return row is not None

    def constraint_pairs(self):
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT kind,text FROM task_constraints WHERE exploration_id=%s ORDER BY id",
                (self.exploration_id,)
            ).fetchall()
        return tuple((r["kind"], r["text"]) for r in rows)

    def seed_raw_goal(self, text: str) -> int:
        """无 LLM Provider 时的 ARTEX 兜底：写入 system 来源原始 Goal 并关联 spawns。"""
        raw = str(text or "").strip()
        if not raw:
            raise ArtexError("invalid_goal")
        with self.database.connect() as conn:
            row = self.store.insert_node(
                conn, self.exploration_id, "goal", "open",
                {"text": raw, "vulnclass": ""}, origin="system",
            )
            self.store.spawn_goal(conn, self.exploration_id, row["id"])
            self.store.log_activity(
                conn, self.exploration_id, "goals_fallback", "无模型：原始目标兜底",
                metadata={"run_id": self.run_id, "goal_ids": [row["id"]], "fallback": True},
            )
        return row["id"]

    def set_goals(self, items, *, initialized: bool = False):
        ids = []
        with self.database.connect() as conn:
            for text, vulnclass in items:
                row = self.store.insert_node(
                    conn, self.exploration_id, "goal", "open",
                    {"text": text, "vulnclass": vulnclass}, origin="goals",
                )
                self.store.spawn_goal(conn, self.exploration_id, row["id"])
                ids.append(row["id"])
            # 只有 GoalsAgent 完整分解成功才写初始化完成标记；人工/MainAgent 新增 Goal 不得冒充初始化。
            kind = "goals_initialized" if initialized else "goals_added"
            summary = "Goals 初始化完成" if initialized else "新增 Goal"
            self.store.log_activity(
                conn, self.exploration_id, kind, summary,
                metadata={"run_id": self.run_id, "goal_ids": ids, "initialized": initialized},
            )
        return tuple(ids)

    def _task_context_conn(self, conn):
        task = conn.execute(
                "SELECT goal,description FROM tasks WHERE id=%s AND deleted_at IS NULL",
                (self.task_id,)
            ).fetchone()
        rows = conn.execute(
            "SELECT kind,text FROM task_constraints WHERE exploration_id=%s ORDER BY id",
            (self.exploration_id,)
        ).fetchall()
        return {"goal": task["goal"] if task else "", "description": task["description"] if task else "",
                "constraints": [{"kind": r["kind"], "text": r["text"]} for r in rows]}

    def node_details(self, ids, limit: int = 10):
        """Planner 按需读取指定节点详情；只返回当前任务内的节点。"""
        clean = []
        for value in ids or []:
            if type(value) is int and value > 0 and value not in clean:
                clean.append(value)
        if not clean or len(clean) > limit:
            raise ArtexError("invalid_node_detail_request")
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT id,kind,state,payload,priority,blocked_reason FROM exploration_nodes "
                "WHERE exploration_id=%s AND id=ANY(%s::bigint[]) ORDER BY id",
                (self.exploration_id, clean),
            ).fetchall()
        return [{"node_id": r["id"], "kind": r["kind"], "state": r["state"],
                 "summary": str((r["payload"] or {}).get("summary")
                                or (r["payload"] or {}).get("text", "")),
                 "priority": r["priority"],
                 "blocked_reason": str(r.get("blocked_reason") or ""),
                 "payload": r["payload"] or {}} for r in rows]

    def planning_history_page(self, offset: int = 0, limit: int = 50, query: str = ""):
        """Planner 历史分页/关键词检索入口；不受近期快照窗口限制。"""
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise ArtexError("invalid_history_page")
        query = (query or "").strip()
        with self.database.connect() as conn:
            fact_total = conn.execute(
                "SELECT count(*) AS n FROM exploration_nodes WHERE exploration_id=%s "
                "AND kind='fact' AND state='confirmed'", (self.exploration_id,)
            ).fetchone()["n"]
            facts = conn.execute(
                "SELECT id,state,payload FROM exploration_nodes WHERE exploration_id=%s "
                "AND kind='fact' AND state='confirmed' "
                "AND (%s = '' OR coalesce(payload->>'summary','') ILIKE %s) "
                "ORDER BY id ASC LIMIT %s OFFSET %s",
                (self.exploration_id, query, f"%{query}%", limit, offset)
            ).fetchall()
            intents = conn.execute(
                "SELECT id,state,payload,priority,blocked_reason FROM exploration_nodes "
                "WHERE exploration_id=%s AND kind='intent' "
                "AND state NOT IN ('done','exhausted','stopped','deleted') "
                "AND (%s = '' OR coalesce(payload->>'summary','') ILIKE %s) "
                "ORDER BY id ASC LIMIT %s OFFSET %s",
                (self.exploration_id, query, f"%{query}%", limit, offset)
            ).fetchall()
        return {
            "offset": offset, "limit": limit, "query": query, "fact_total": fact_total,
            "facts": [{"fact_id": r["id"], "state": r["state"],
                       "summary": str((r["payload"] or {}).get("summary", "")),
                       "provenance": str((r["payload"] or {}).get("provenance", ""))}
                      for r in facts],
            "intents": [{"intent_id": r["id"], "state": r["state"],
                         "summary": str((r["payload"] or {}).get("summary", "")),
                         "priority": r["priority"],
                         "blocked_reason": str(r.get("blocked_reason") or "")}
                        for r in intents],
        }

    def planning_history(self):
        """ Planner 可用的历史窗口外检索：总数、最早 Fact、最早未完成 Intent。 """
        with self.database.connect() as conn:
            total = conn.execute(
                "SELECT count(*) AS n FROM exploration_nodes WHERE exploration_id=%s "
                "AND kind='fact' AND state='confirmed'", (self.exploration_id,)
            ).fetchone()["n"]
            facts = conn.execute(
                "SELECT id,state,payload FROM exploration_nodes WHERE exploration_id=%s "
                "AND kind='fact' AND state='confirmed' ORDER BY id ASC LIMIT 5",
                (self.exploration_id,)
            ).fetchall()
            intents = conn.execute(
                "SELECT id,state,payload,priority,blocked_reason FROM exploration_nodes "
                "WHERE exploration_id=%s AND kind='intent' "
                "AND state NOT IN ('done','exhausted','stopped','deleted') ORDER BY id ASC LIMIT 5",
                (self.exploration_id,)
            ).fetchall()
            intent_total = conn.execute(
                "SELECT count(*) AS n FROM exploration_nodes WHERE exploration_id=%s AND kind='intent' "
                "AND state NOT IN ('done','exhausted','stopped','deleted')", (self.exploration_id,)
            ).fetchone()["n"]
        return {
            "fact_total": total,
            "intent_total": intent_total,
            "oldest_facts": [{"fact_id": r["id"], "state": r["state"],
                              "summary": str((r["payload"] or {}).get("summary", "")),
                              "provenance": str((r["payload"] or {}).get("provenance", "")),
                              "confidence": str((r["payload"] or {}).get("confidence", ""))}
                             for r in facts],
            "oldest_intents": [{"intent_id": r["id"], "state": r["state"],
                                 "summary": str((r["payload"] or {}).get("summary", "")),
                                 "priority": r["priority"],
                                 "blocked_reason": str(r.get("blocked_reason") or "")}
                                for r in intents],
        }

    def task_context(self):
        with self.database.connect() as conn:
            return self._task_context_conn(conn)

    def record_budget_settlement(self, role: str, reason: str, usage: dict, counts: dict,
                                 intent_id: int | None = None):
        with self.database.connect() as conn:
            self.store.log_activity(
                conn, self.exploration_id, "agent_budget_settlement", "Agent 预算结算",
                node_id=intent_id,
                metadata={"run_id": self.run_id, "role": role, "reason": reason,
                          "usage": usage, "counts": counts, "intent_id": intent_id})

    def latest_settlement(self, intent_id: int):
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT metadata FROM activity WHERE exploration_id=%s AND kind='agent_budget_settlement' "
                "AND metadata->>'intent_id' = %s ORDER BY id DESC LIMIT 1",
                (self.exploration_id, str(intent_id))
            ).fetchone()
        return (row["metadata"] or {}) if row else {}

    def _log_todos(self, conn, todos):
        data = [{"id": t.id, "text": t.text, "done": t.done,
                 "status": getattr(t, "status", "completed" if t.done else "pending")} for t in todos]
        self.store.log_activity(
            conn, self.exploration_id, "planner_todo", "Planner Todo 更新",
            metadata={"run_id": self.run_id, "todos": data})
        return data

    def set_todos(self, todos):
        with self.database.connect() as conn:
            return self._log_todos(conn, todos)

    def get_todos(self):
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT metadata FROM activity WHERE exploration_id=%s AND kind='planner_todo' "
                "ORDER BY id DESC LIMIT 1", (self.exploration_id,)
            ).fetchone()
        return list((row["metadata"] or {}).get("todos", [])) if row else []

    def relations(self):
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT src_id,rel,dst_id FROM exploration_edges WHERE exploration_id=%s "
                "ORDER BY created_at DESC, src_id DESC, dst_id DESC LIMIT 500", (self.exploration_id,)
            ).fetchall()
        return [{"src_id": r["src_id"], "rel": r["rel"], "dst_id": r["dst_id"]} for r in rows]

    def has_running_work(self) -> bool:
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM exploration_nodes WHERE exploration_id=%s AND kind='intent' "
                "AND state='running' LIMIT 1", (self.exploration_id,)
            ).fetchone()
        return row is not None

    def has_ready_work(self) -> bool:
        """当前可立即领取的 open Intent 是否存在（不把未来定时任务算作 ready）。"""
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM exploration_nodes WHERE exploration_id=%s AND kind='intent' "
                "AND state='open' AND ("
                " NOT (payload ? 'not_before')"
                " OR (jsonb_typeof(payload->'not_before_unix') = 'number'"
                "     AND (payload->>'not_before_unix') ~ '^-?[0-9]+$'"
                "     AND (payload->>'not_before') ~ '(Z|[+-][0-9]{2}:[0-9]{2})$'"
                "     AND (payload->>'not_before_unix')::numeric <= extract(epoch FROM now()))) "
                "LIMIT 1", (self.exploration_id,)
            ).fetchone()
        return row is not None

    def next_work_delay(self):
        """返回下一个未来定时 Intent 的等待秒数；无明确未来时间返回 None。"""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT payload FROM exploration_nodes WHERE exploration_id=%s AND kind='intent' "
                "AND state='open'", (self.exploration_id,)
            ).fetchall()
        delays = []
        for row in rows:
            raw = (row["payload"] or {}).get("not_before")
            value = (row["payload"] or {}).get("not_before_unix")
            if not raw or isinstance(value, bool) or not isinstance(value, int):
                continue
            try:
                raw_due = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except ValueError:
                continue
            if raw_due.tzinfo is None or raw_due.utcoffset() is None:
                continue
            expected = int(raw_due.timestamp()) + (1 if raw_due.microsecond else 0)
            if value != expected:
                continue
            try:
                due = datetime.fromtimestamp(value, timezone.utc)
            except (ValueError, OSError):
                continue
            delays.append(max(0.0, (due - now).total_seconds()))
        return min(delays) if delays else None

    def has_work(self) -> bool:
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM exploration_nodes WHERE exploration_id=%s AND kind='intent' "
                "AND state IN ('open','running') LIMIT 1", (self.exploration_id,)
            ).fetchone()
        return row is not None

    def sweep_expired_claims(self, ttl_seconds: int = 30) -> int:
        with self.database.connect() as conn:
            cur = conn.execute(
                "UPDATE exploration_nodes SET state='open', blocked_reason=NULL, "
                "unclaim_token=NULL, owner=NULL, last_heartbeat_at=now(), content_version=content_version+1 "
                "WHERE exploration_id=%s AND kind='intent' AND state='running' "
                "AND (last_heartbeat_at IS NULL OR last_heartbeat_at < now() - make_interval(secs => %s))",
                (self.exploration_id, ttl_seconds),
            )
            return cur.rowcount

    def claim_next(self, owner: str):
        with self.database.connect() as conn:
            conn.execute(
                "UPDATE exploration_nodes SET state='open', blocked_reason=NULL, "
                "unclaim_token=NULL, owner=NULL, last_heartbeat_at=now(), content_version=content_version+1 "
                "WHERE exploration_id=%s AND kind='intent' AND state='running' "
                "AND (last_heartbeat_at IS NULL OR last_heartbeat_at < now() - interval '30 seconds')",
                (self.exploration_id,),
            )
            rows = conn.execute(
                "SELECT id,payload,priority FROM exploration_nodes WHERE exploration_id=%s "
                "AND kind='intent' AND state='open' AND ("
                " NOT (payload ? 'not_before')"
                " OR (jsonb_typeof(payload->'not_before_unix') = 'number'"
                "     AND (payload->>'not_before_unix') ~ '^-?[0-9]+$'"
                "     AND (payload->>'not_before') ~ '(Z|[+-][0-9]{2}:[0-9]{2})$'"
                "     AND (payload->>'not_before_unix')::numeric <= extract(epoch FROM now()))"
                ") ORDER BY priority DESC,id LIMIT 20",
                (self.exploration_id,),
            ).fetchall()
            for row in rows:
                payload = row["payload"] or {}
                if "not_before" in payload:
                    value = payload.get("not_before_unix")
                    if isinstance(value, bool) or not isinstance(value, int):
                        continue
                    if value > int(__import__("time").time()):
                        continue
                token = secrets.token_hex(16)
                updated = conn.execute(
                    "UPDATE exploration_nodes SET state='running', owner=%s, unclaim_token=%s, "
                    "last_heartbeat_at=now(), content_version=content_version+1 "
                    "WHERE id=%s AND exploration_id=%s AND state='open' RETURNING id",
                    (owner, token, row["id"], self.exploration_id),
                ).fetchone()
                if updated:
                    payload = dict(row["payload"])
                    return WorkerInput(row["id"], token, str(payload.get("summary", "")), payload, owner)
        return None

    def claim_is_current(self, intent_id: int, token: str) -> bool:
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM exploration_nodes WHERE exploration_id=%s AND id=%s "
                "AND kind='intent' AND state='running' AND unclaim_token=%s",
                (self.exploration_id, intent_id, token),
            ).fetchone()
        return row is not None

    def heartbeat(self, intent_id: int, token: str, owner: str) -> bool:
        with self.database.connect() as conn:
            cur = conn.execute(
                "UPDATE exploration_nodes SET last_heartbeat_at=now() WHERE id=%s AND exploration_id=%s "
                "AND kind='intent' AND state='running' AND owner=%s AND unclaim_token=%s",
                (intent_id, self.exploration_id, owner, token),
            )
            return cur.rowcount == 1

    def settle(self, intent_id: int, token: str, state: str, reason: str = "") -> bool:
        if state not in ("paused", "done", "blocked", "stopped", "exhausted"):
            raise ArtexError("invalid_state")
        with self.database.connect() as conn:
            cur = conn.execute(
                "UPDATE exploration_nodes SET state=%s, blocked_reason=%s, "
                "completed_at=CASE WHEN %s THEN COALESCE(completed_at, now()) ELSE completed_at END, "
                "unclaim_token=NULL, last_heartbeat_at=now(), content_version=content_version+1 "
                "WHERE id=%s AND exploration_id=%s AND kind='intent' AND state='running' AND unclaim_token=%s",
                (state, (reason or None) if state == "blocked" else None,
                 state in ("done", "exhausted", "stopped"),
                 intent_id, self.exploration_id, token),
            )
            if cur.rowcount != 1:
                return False
            self.store.log_activity(
                conn, self.exploration_id, "intent_settled", "Intent 已结算", node_id=intent_id,
                metadata={"run_id": self.run_id, "state": state, "reason": reason},
            )
            return True

    def write_working_fact(self, intent_id: int, token: str, summary: str, payload: dict, source: str,
                           provenance: str, confidence: str, observations=None,
                           provenance_activity_id: int | None = None):
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT id FROM exploration_nodes WHERE exploration_id=%s AND id=%s "
                "AND kind='intent' AND state='running' AND unclaim_token=%s FOR UPDATE",
                (self.exploration_id, intent_id, token)
            ).fetchone()
            if row is None:
                raise ArtexError("claim_lost")
            verified = (provenance == "observed" and confidence == "observed"
                        and type(provenance_activity_id) is int and provenance_activity_id > 0
                        and source in ("local", "mock", "tool_output"))
            fact_payload = {"summary": summary, "intent_id": intent_id, "payload": payload,
                            "provenance": provenance, "confidence": confidence, "source": source,
                            "observations": observations or [], "working": True,
                            "provenance_activity_id": provenance_activity_id}
            fact = self.store.insert_node(
                conn, self.exploration_id, "fact", "confirmed" if verified else "dismissed",
                fact_payload, origin="worker", complete=verified,
            )
            self._edge(conn, intent_id, "yields", fact["id"])
            self.store.log_activity(
                conn, self.exploration_id, "worker_working_fact", "Worker 中间 Fact",
                node_id=intent_id, metadata={"run_id": self.run_id, "intent_id": intent_id,
                                              "fact_id": fact["id"], "verified": verified},
            )
            return fact["id"]

    def write_fact(self, intent_id: int, token: str, summary: str, payload: dict, source: str = "mock",
                   provenance: str = "model", confidence: str = "unverified", observations=None,
                   settle_state: str = "done", blocked_reason: str = "",
                   provenance_activity_id: int | None = None):
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT id FROM exploration_nodes WHERE exploration_id=%s AND id=%s "
                "AND kind='intent' AND state='running' AND unclaim_token=%s FOR UPDATE",
                (self.exploration_id, intent_id, token),
            ).fetchone()
            if row is None:
                raise ArtexError("claim_lost")
            fact_payload = {
                "summary": summary,
                "intent_id": intent_id,
                "payload": payload,
                "provenance": provenance,
                "confidence": confidence,
                "source": source,
                "observations": observations or [],
                "provenance_activity_id": provenance_activity_id,
            }
            verified = (provenance == "observed" and confidence == "observed"
                        and type(provenance_activity_id) is int and provenance_activity_id > 0
                        and source in ("local", "mock", "tool_output"))
            fact = self.store.insert_node(
                conn, self.exploration_id, "fact", "confirmed" if verified else "dismissed",
                fact_payload, origin="worker", complete=True,
            )
            self._edge(conn, intent_id, "yields", fact["id"])
            conn.execute(
                "UPDATE exploration_nodes SET state=%s, blocked_reason=%s, "
                "completed_at=CASE WHEN %s THEN COALESCE(completed_at, now()) ELSE completed_at END, "
                "unclaim_token=NULL, last_heartbeat_at=now(), content_version=content_version+1 WHERE id=%s",
                (settle_state, (blocked_reason or None) if settle_state == "blocked" else None,
                 settle_state in ("done", "exhausted", "stopped"), intent_id),
            )
            self.store.log_activity(
                conn, self.exploration_id, "intent_result", "Worker 写入 Fact",
                node_id=intent_id, metadata={"run_id": self.run_id, "intent_id": intent_id,
                                              "fact_id": fact["id"]},
            )
            return fact["id"]
