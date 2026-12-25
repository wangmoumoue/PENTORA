"""ARTEX 风格 Planner/Worker + EngineRuntime 调度切片（真实 DB、Mock Provider）。"""

import asyncio
import json
import pytest
import httpx
from time import monotonic, sleep

from fastapi.testclient import TestClient

from pentora.agent.artex.goals import ConstraintDraft, GoalItemDraft, GoalsDraft, GoalsAgent, GoalProviderUnavailable, ScopeDraft
from pentora.agent.artex.main import MainAgent, MainDraft
from pentora.agent.artex.models import (
    GoalProofDraft,
    IntentDraft,
    PlannerDraft,
    WaitDraft,
    WorkerAnswerDraft,
    TodoDraft,
)
from pentora.agent.artex.planner import PlannerAgent
from pentora.agent.artex.tools import ToolRegistry
from pentora.agent.artex.repository import ArtexError, ArtexRepository
from pentora.agent.artex.worker import WorkerAgent
from pentora.database import Database
from pentora.engine import EngineConfig
from pentora.engine.tests.test_integration import settings
from pentora.graphs.exploration.models import NodeWrite
from pentora.llm.mock import MockLLMProvider
from pentora.llm.models import ProviderConfig, TokenUsage
from pentora.llm.provider import _Reply
from pentora.server.app import create_app


def _provider_factory():
    def factory(profile, request_id):
        provider = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})

        async def send(key, request, schema):
            if request.output is GoalsDraft:
                draft = GoalsDraft(constraints=[], scopes=[], goals=[GoalItemDraft(text="自动生成的目标", vulnclass="")], reason="")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(2, 1), provider.config.model)
            if request.output is PlannerDraft:
                user = json.loads(request.messages[-1].content)
                goals = user["goals"]
                facts = user["facts"]
                open_goals = [g for g in goals if g["state"] == "open"]
                if facts and open_goals:
                    draft = PlannerDraft(
                        decision="progress", done=True, intents=[], proofs=[
                            GoalProofDraft(goal_id=open_goals[0]["goal_id"],
                                           evidence_id=facts[0]["fact_id"], reason="fact 已核验")
                        ], wait=WaitDraft(prerequisite_ids=[], reason=""), reason="prove", todos=[], history_query="", history_offset=0, detail_node_ids=[])
                else:
                    draft = PlannerDraft(
                        decision="progress", done=True, intents=[
                            IntentDraft(summary="核对合成材料", priority=5, parent_ids=[], asset_ids=[])
                        ], proofs=[], wait=WaitDraft(prerequisite_ids=[], reason=""), reason="dispatch", todos=[], history_query="", history_offset=0, detail_node_ids=[])
                text = json.dumps(draft.model_dump(mode="json"), ensure_ascii=False)
            else:
                user = json.loads(request.messages[-1].content)
                if not user.get("observations"):
                    draft = WorkerAnswerDraft(action="observe", summary="", payload_json="",
                                              observation_request="读取本地材料", reason="")
                else:
                    draft = WorkerAnswerDraft(action="answer", summary="核对合成材料",
                                              payload_json='{"ok": true}', observation_request="",
                                              reason="")
                text = json.dumps(draft.model_dump(mode="json"), ensure_ascii=False)
            return _Reply(text, "stop", TokenUsage(2, 1), provider.config.model)

        provider._send = send
        return provider
    return factory


def _terminal(svc, tid):
    deadline = monotonic() + 20
    while monotonic() < deadline:
        task = svc.detail(tid)
        if task["status"] in ("completed", "failed", "stopped", "timeout", "interrupted", "paused"):
            return task
        sleep(0.05)
    raise AssertionError("task did not settle")


def test_artex_goal_intent_fact_proof_engine(database_dsn):
    db = Database(database_dsn)
    provider_factory = _provider_factory()

    def factory(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        planner = PlannerAgent(repo, provider_factory=provider_factory)
        worker = WorkerAgent(
            repo, provider_factory=provider_factory,
            evidence_verifier=lambda item, summary, payload, observations: {
                "accepted": payload == {"ok": True} and bool(observations),
                "provenance": "observed", "confidence": "observed",
            },
            observation_tool=lambda request, item: {"request": request, "value": "mock-observed"},
        )
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=planner, worker=worker, artex=True)

    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=2),
                     goals_factory=factory)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "完成本地合成材料核对", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        goal = app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "完成核对"}, origin="human"))
        app.state.tasks.control(tid, "start")
        task = _terminal(app.state.tasks, tid)
        assert task["status"] == "completed", task
        with app.state.database.connect() as conn:
            goal_row = conn.execute("SELECT state FROM exploration_nodes WHERE id=%s", (goal["id"],)).fetchone()
            assert goal_row["state"] == "met"
            intents = conn.execute(
                "SELECT id,state,unclaim_token FROM exploration_nodes "
                "WHERE exploration_id=%s AND kind='intent'", (task["exploration_id"],)
            ).fetchall()
            assert len(intents) == 1 and intents[0]["state"] == "done"
            assert intents[0]["unclaim_token"] is None
            facts = conn.execute(
                "SELECT id,payload FROM exploration_nodes WHERE exploration_id=%s AND kind='fact' "
                "AND state='confirmed'", (task["exploration_id"],)
            ).fetchall()
            assert len(facts) == 1
            assert facts[0]["payload"]["intent_id"] == intents[0]["id"]
            proof = conn.execute(
                "SELECT 1 FROM exploration_edges WHERE exploration_id=%s AND rel='proves' "
                "AND src_id=%s AND dst_id=%s",
                (task["exploration_id"], facts[0]["id"], goal["id"])
            ).fetchone()
            assert proof is not None


def test_artex_claim_is_atomic_and_token_fenced(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=2))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "claim fencing", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        node = app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "检查材料"}, origin="planner"))
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        first = repo.claim_next("owner-a")
        assert first is not None and first.intent_id == node["id"] and first.token
        assert repo.claim_next("owner-b") is None
        assert repo.heartbeat(first.intent_id, "wrong", "owner-a") is False
        assert repo.settle(first.intent_id, "wrong", "done") is False
        assert repo.settle(first.intent_id, first.token, "done") is True
        with app.state.database.connect() as conn:
            row = conn.execute("SELECT state,unclaim_token,owner FROM exploration_nodes WHERE id=%s",
                               (first.intent_id,)).fetchone()
            assert row["state"] == "done" and row["unclaim_token"] is None


def test_stop_settles_running_intent(database_dsn):
    db = Database(database_dsn)
    provider_factory = _provider_factory()

    class BlockingWorker:
        async def execute(self, item):
            await asyncio.sleep(60)

    def factory(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=PlannerAgent(repo, provider_factory=provider_factory),
            worker=BlockingWorker(), artex=True)

    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=factory)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "停止结算", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "完成停止测试"}, origin="human"))
        exp = app.state.tasks.detail(tid)["exploration_id"]
        app.state.tasks.control(tid, "start")
        deadline = monotonic() + 10
        running = None
        while monotonic() < deadline:
            with app.state.database.connect() as conn:
                running = conn.execute(
                    "SELECT id,state,unclaim_token FROM exploration_nodes "
                    "WHERE exploration_id=%s AND kind='intent' AND state='running'", (exp,)
                ).fetchone()
            if running:
                break
            sleep(0.05)
        assert running is not None
        app.state.tasks.control(tid, "stop", "review-stop")
        task = _terminal(app.state.tasks, tid)
        assert task["status"] == "stopped"
        with app.state.database.connect() as conn:
            row = conn.execute(
                "SELECT state,unclaim_token FROM exploration_nodes WHERE id=%s", (running["id"],)
            ).fetchone()
            assert row["state"] == "stopped"
            assert row["unclaim_token"] is None


def test_stop_during_claim_return_settles(database_dsn, monkeypatch):
    """数据库已经 claim、线程尚未返回时停止，也必须回滚 running/token。"""
    original = ArtexRepository.claim_next
    def slow_claim(self, owner):
        item = original(self, owner)
        if item is not None:
            sleep(0.25)
        return item
    monkeypatch.setattr(ArtexRepository, "claim_next", slow_claim)
    db = Database(database_dsn)
    provider_factory = _provider_factory()

    class BlockingWorker:
        async def execute(self, item):
            await asyncio.sleep(60)

    def factory(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=PlannerAgent(repo, provider_factory=provider_factory),
            worker=BlockingWorker(), artex=True)

    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=factory)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "claim 竞争", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "竞争终止"}, origin="human"))
        exp = app.state.tasks.detail(tid)["exploration_id"]
        app.state.tasks.control(tid, "start")
        deadline = monotonic() + 10
        running = None
        while monotonic() < deadline:
            with app.state.database.connect() as conn:
                running = conn.execute(
                    "SELECT id,state,unclaim_token FROM exploration_nodes "
                    "WHERE exploration_id=%s AND kind='intent' AND state='running'", (exp,)
                ).fetchone()
            if running:
                break
            sleep(0.01)
        assert running is not None
        app.state.tasks.control(tid, "stop", "race-stop")
        task = _terminal(app.state.tasks, tid)
        assert task["status"] == "stopped"
        with app.state.database.connect() as conn:
            row = conn.execute(
                "SELECT state,unclaim_token FROM exploration_nodes WHERE id=%s", (running["id"],)
            ).fetchone()
            assert row["state"] == "stopped"
            assert row["unclaim_token"] is None


def test_goal_completion_requires_valid_proof(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "proof 校验", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        goal = app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "需要证据"}, origin="human"))
        task = app.state.tasks.detail(tid)
        with app.state.database.connect() as conn:
            activity = app.state.exploration.store.log_activity(
                conn, task["exploration_id"], "worker_observation", "观察记录",
                metadata={"request": "查看", "observation": {"value": "observed"}})
        fact = app.state.exploration.create_node(
            tid, NodeWrite(kind="fact", state="confirmed",
                           payload={"summary": "观察证据", "provenance": "observed",
                                    "confidence": "observed", "source": "mock",
                                    "provenance_activity_id": activity["id"]}, origin="worker"))
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        assert repo.goals_met() is False
        assert repo.prove_goal(goal["id"], fact["id"], "观察到") is True
        assert repo.goals_met() is True
        assert repo.prove_goal(goal["id"], fact["id"], "重复") is False
        with app.state.database.connect() as conn:
            conn.execute("UPDATE exploration_nodes SET state='dismissed' WHERE id=%s", (fact["id"],))
        assert repo.goals_met() is False


def test_partial_proof_does_not_wait_forever_with_no_work(database_dsn):
    db = Database(database_dsn)
    provider_factory = _provider_factory()

    def factory(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=PlannerAgent(repo, provider_factory=provider_factory),
            worker=WorkerAgent(repo, provider_factory=provider_factory), artex=True)

    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=2),
                     goals_factory=factory)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "两个目标", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "目标一"}, origin="human"))
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "目标二"}, origin="human"))
        task0 = app.state.tasks.detail(tid)
        with app.state.database.connect() as conn:
            activity = app.state.exploration.store.log_activity(
                conn, task0["exploration_id"], "worker_observation", "已观察",
                metadata={"request": "查看", "observation": {"value": "observed"}})
        app.state.exploration.create_node(
            tid, NodeWrite(kind="fact", state="confirmed",
                           payload={"summary": "已观察证据", "provenance": "observed",
                                    "confidence": "observed", "source": "mock",
                                    "provenance_activity_id": activity["id"]}, origin="worker"))
        app.state.tasks.control(tid, "start")
        task = _terminal(app.state.tasks, tid)
        assert task["status"] == "completed", task


def test_goals_agent_creates_goal_before_planning(database_dsn):
    db = Database(database_dsn)
    provider_factory = _provider_factory()

    def factory(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=GoalsAgent(repo, provider_factory=provider_factory),
            planner=PlannerAgent(repo, provider_factory=provider_factory),
            worker=WorkerAgent(repo, provider_factory=provider_factory,
                               evidence_verifier=lambda item, summary, payload, observations: {
                                   "accepted": payload == {"ok": True} and bool(observations),
                                   "provenance": "observed", "confidence": "observed"},
                               observation_tool=lambda request, item: {"value": "observed"}),
            artex=True)

    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=factory)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "自动目标测试", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.tasks.control(tid, "start")
        task = _terminal(app.state.tasks, tid)
        assert task["status"] == "completed", task
        with app.state.database.connect() as conn:
            goal = conn.execute(
                "SELECT id,state,payload FROM exploration_nodes WHERE exploration_id=%s AND kind='goal'",
                (task["exploration_id"],)).fetchone()
            assert goal["state"] == "met"
            assert goal["payload"]["text"] == "自动生成的目标"


def test_tool_registry_audits_calls(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "工具审计", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        node = app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "测试工具"}, origin="planner"))
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        registry = ToolRegistry(repo)
        registry.register("observe", lambda request, intent_id: {"value": "ok"})
        ok = registry.call("observe", "读取测试", node["id"])
        denied = registry.call("unknown", "x", node["id"])
        assert ok.status == "success" and ok.call_id
        assert denied.status == "denied" and denied.error == "unknown_tool"
        with app.state.database.connect() as conn:
            rows = conn.execute(
                "SELECT metadata FROM activity WHERE exploration_id=%s AND kind='worker_tool_call' ORDER BY id",
                (task["exploration_id"],)).fetchall()
            assert len(rows) == 2
            assert rows[0]["metadata"]["call_id"] == ok.call_id
            assert rows[0]["metadata"]["output_digest"]
            assert rows[1]["metadata"]["status"] == "denied"


def test_main_agent_chat_adds_goal(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "MainAgent", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], task["run_id"])

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                draft = MainDraft(action="add_goal", goal_text="MainAgent 添加的目标", vulnclass="",
                                  goal_id=0, intent_id=0, message="", reason="")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p

        events = []
        agent = MainAgent(repo, provider_factory=factory, notify=events.append)
        asyncio.run(agent.chat("新增一个目标"))
        assert events == ["add_goal"]
        with app.state.database.connect() as conn:
            row = conn.execute(
                "SELECT state,payload FROM exploration_nodes WHERE exploration_id=%s AND kind='goal'",
                (task["exploration_id"],)).fetchone()
            assert row is not None and row["state"] == "open"
            assert row["payload"]["text"] == "MainAgent 添加的目标"


def test_openai_transcript_store_restore(tmp_path):
    from pydantic import BaseModel, ConfigDict
    from pentora.agent.core.models import TurnInput
    from pentora.agent.core.prompt import PromptTemplate
    from pentora.agent.core.session import AgentSession, SessionScope
    from pentora.agent.core.transcript import TranscriptStore
    from pentora.llm import OpenAIProvider, ProviderConfig
    from pentora.llm.models import CallContext

    class Answer(BaseModel):
        model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
        text: str

    def handler(request):
        return httpx.Response(200, json={
            "id": "sample", "object": "chat.completion", "created": 1,
            "model": "test-model-1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"text":"ok"}'},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16,
                      "prompt_tokens_details": {"cached_tokens": 3}},
        })

    def provider():
        return OpenAIProvider(ProviderConfig("test-model", profile_id=1),
                              base_url="https://model.invalid/v1", api_key="synthetic-key",
                              transport=httpx.MockTransport(handler))

    async def main():
        store = TranscriptStore(tmp_path / "agent-transcript")
        template = PromptTemplate("t", "v1", "你是测试助手。")
        scope = SessionScope(namespace="artex", owner_id="worker", conversation_id="c1",
                             task_id=1, exploration_id=1, role="worker", run_id=1, work_id=1,
                             source="openai", template_id="t", template_version="v1")
        async with provider() as p:
            async with await AgentSession.create(scope, p, template, store=store,
                                                   max_turns_per_run=1) as session:
                result = await session.run_turn(TurnInput("第一轮", CallContext("oai-1"), output=Answer))
                assert result.response is not None
        async with provider() as p:
            async with await AgentSession.restore(scope, p, template, store=store,
                                                   max_turns_per_run=2) as session:
                restored = session.history()
                assert len(restored) == 2
                assert restored[0].content == "第一轮"
                await session.run_turn(TurnInput("第二轮", CallContext("oai-2"), output=Answer))
                assert len(session.history()) == 4
    asyncio.run(main())


def test_planner_todo_survives_app_restart(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "Todo 重启", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        repo.set_todos([TodoDraft(id="t1", text="继续核对", done=False, status="pending")])
    # 新应用实例读取同一 PostgreSQL activity，Todo 不依赖进程内存。
    app2 = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app2, base_url="http://localhost"):
        repo2 = ArtexRepository(db, app2.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        todos = repo2.get_todos()
        assert todos == [{"id": "t1", "text": "继续核对", "done": False, "status": "pending"}]


def test_main_control_http_adds_goal(database_dsn):
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "MainControl HTTP", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        response = client.post(f"/api/tasks/{tid}/main/control", json={
            "action": "add_goal", "goal_text": "HTTP 增加的目标", "vulnclass": ""})
        response.raise_for_status()
        assert response.json()["applied"] is True
        task = app.state.tasks.detail(tid)
        with app.state.database.connect() as conn:
            row = conn.execute(
                "SELECT payload FROM exploration_nodes WHERE exploration_id=%s AND kind='goal' "
                "ORDER BY id DESC LIMIT 1", (task["exploration_id"],)
            ).fetchone()
            assert row is not None and row["payload"]["text"] == "HTTP 增加的目标"


def test_local_asset_and_finding_services_can_write(database_dsn):
    from pentora.graphs.asset.models import AssetWrite
    from pentora.findings.models import FindingWrite
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "本地资产发现", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "sub.library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        asset = app.state.assets.ingest(
            AssetWrite(type="subdomain", domain="sub.library.example.org"), task_id=tid)
        finding = app.state.findings.create(tid, FindingWrite(
            vulnclass="synthetic", name="本地合成发现", summary="用于 Worker Finding 写回接口测试",
            confidence=50, asset_ids=[asset["id"]]))
        assert asset["id"] and finding["id"]


def test_worker_finding_and_asset_callbacks_write_local_services(database_dsn):
    from pentora.graphs.asset.models import AssetWrite
    from pentora.findings.models import FindingWrite
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "Worker 产出", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "sub.library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        intent = app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "写出本地资产与发现"}, origin="planner"))
        task = app.state.tasks.detail(tid)
        run_id = task["run_id"] or 1
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], run_id)
        item = repo.claim_next("owner-test")
        assert item is not None
        asset_ids = []
        calls = []

        def asset_writer(item, summary, body):
            result = app.state.assets.ingest(AssetWrite(**body), task_id=tid)
            asset_ids.append(result["id"])
            return {"asset_id": result["id"]}

        def finding_writer(item, summary, body):
            result = app.state.findings.create(tid, FindingWrite(**body))
            return {"finding_id": result["id"]}

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(1)
                if len(calls) == 1:
                    draft = WorkerAnswerDraft(action="record_asset", summary="登记本地资产",
                                              payload_json=json.dumps({"type": "subdomain",
                                                                       "domain": "sub.library.example.org"}),
                                              observation_request="", reason="")
                elif len(calls) == 2:
                    draft = WorkerAnswerDraft(
                        action="record_finding", summary="登记本地发现",
                        payload_json=json.dumps({"vulnclass": "synthetic", "name": "本地发现",
                                                 "summary": "Worker 回调测试", "confidence": 50,
                                                 "asset_ids": asset_ids}), observation_request="", reason="")
                elif len(calls) == 3:
                    draft = WorkerAnswerDraft(action="observe", summary="",
                                              payload_json="", observation_request="查看本地上下文",
                                              reason="")
                else:
                    draft = WorkerAnswerDraft(action="answer", summary="本地结论",
                                              payload_json='{"ok": true}', observation_request="", reason="")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p
        worker = WorkerAgent(
            repo, provider_factory=factory,
            observation_tool=lambda request, item: {"value": "ok"},
            evidence_verifier=lambda item, summary, payload, observations: {
                "accepted": payload == {"ok": True} and bool(observations),
                "provenance": "observed", "confidence": "observed"},
            finding_writer=finding_writer, asset_writer=asset_writer)
        result = asyncio.run(worker.execute(item))
        assert result.state == "done"
        assert result.write_counts["assets"] == 1
        assert result.write_counts["findings"] == 1
        assert result.write_counts["facts"] == 1
        with app.state.database.connect() as conn:
            assert conn.execute("SELECT count(*) AS n FROM assets WHERE id=%s", (asset_ids[0],)).fetchone()["n"] == 1
            assert conn.execute("SELECT count(*) AS n FROM findings WHERE task_id=%s",
                                (tid,)).fetchone()["n"] == 1


def test_worker_budget_counters_are_per_execution(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "Worker 预算隔离", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        for n in (1, 2):
            app.state.exploration.create_node(
                tid, NodeWrite(kind="intent", state="open",
                               payload={"summary": f"工作 {n}"}, origin="planner"))
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"],
                               task["run_id"] or 1)

        prompts = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            calls = []
            async def send(key, request, schema):
                prompts.append(json.loads(request.messages[-1].content))
                calls.append(1)
                if len(calls) % 2 == 1:
                    draft = WorkerAnswerDraft(action="observe", summary="观察",
                                              payload_json="", observation_request="读取",
                                              reason="")
                else:
                    draft = WorkerAnswerDraft(action="answer", summary="完成",
                                              payload_json='{"ok": true}', observation_request="", reason="")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p
        worker = WorkerAgent(
            repo, provider_factory=factory, max_tool_calls=1,
            observation_tool=lambda request, item: {"value": "ok"},
            evidence_verifier=lambda item, summary, payload, observations: {
                "accepted": payload == {"ok": True} and bool(observations),
                "provenance": "observed", "confidence": "observed"})
        first = repo.claim_next("owner-test")
        assert first is not None
        assert repo.steer_intent(first.intent_id, "只做本地核对")
        r1 = asyncio.run(worker.execute(first))
        second = repo.claim_next("owner-test")
        assert second is not None
        r2 = asyncio.run(worker.execute(second))
        assert r1.state == "done" and r1.write_counts["tool_calls"] == 1
        assert r1.observed == 1 and r1.write_counts["observed"] == 1
        assert r2.state == "done" and r2.write_counts["tool_calls"] == 1
        assert r2.observed == 1 and r2.write_counts["observed"] == 1
        # 工具预算耗尽后，下一次模型请求前就应收到 wrap-up 指令，而不是再等一轮。
        assert prompts[0]["wrapup"] is False
        assert prompts[1]["wrapup"] is True
        assert prompts[3]["wrapup"] is True
        assert prompts[0]["guidance"] == ["只做本地核对"]
        assert prompts[1]["guidance"] == []
        assert prompts[2]["guidance"] == []


def test_worker_turn_limit_returns_intermediate_write_counts(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "Worker 中间成果", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open",
                           payload={"summary": "中间 Fact 后达到轮次上限"}, origin="planner"))
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"],
                               task["run_id"] or 1)
        item = repo.claim_next("owner-test")
        assert item is not None

        prompts = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                prompts.append(json.loads(request.messages[-1].content))
                draft = WorkerAnswerDraft(action="record_fact", summary="中间事实",
                                          payload_json='{"ok": true}', observation_request="", reason="")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p
        worker = WorkerAgent(
            repo, provider_factory=factory, max_turns=1,
            evidence_verifier=lambda item, summary, payload, observations: {
                "accepted": payload == {"ok": True}, "provenance": "observed",
                "confidence": "observed"})
        result = asyncio.run(worker.execute(item))
        assert result.state == "exhausted"
        assert result.reason_code == "worker_turn_limit"
        assert result.write_counts["facts"] == 1
        assert len(result.fact_ids) == 1
        with app.state.database.connect() as conn:
            row = conn.execute(
                "SELECT state,blocked_reason,completed_at,unclaim_token FROM exploration_nodes WHERE id=%s",
                (item.intent_id,)).fetchone()
            assert row["state"] == "exhausted"
            assert row["blocked_reason"] is None
            assert row["completed_at"] is not None
            assert row["unclaim_token"] is None
        assert len(prompts) == 2
        assert prompts[0].get("wrapup") is False
        assert prompts[1].get("wrapup") is True
        assert "wrapup_instruction" in prompts[1]


def test_todo_done_and_status_must_agree():
    from pydantic import ValidationError
    assert TodoDraft(id="t1", text="完成", done=True, status="completed").done is True
    with pytest.raises(ValidationError):
        TodoDraft(id="t1", text="矛盾", done=True, status="pending")
    with pytest.raises(ValidationError):
        TodoDraft(id="t1", text="矛盾", done=False, status="completed")


def test_wait_prerequisite_semantics(database_dsn):
    from datetime import datetime, timedelta, timezone
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "等待条件", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        future_dt = datetime.now(timezone.utc) + timedelta(minutes=5)
        future = future_dt.isoformat()
        n_future = app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open",
                           payload={"summary": "future", "not_before": future},
                           origin="planner"))["id"]
        n_paused = app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="paused", payload={"summary": "paused"}, origin="planner"))["id"]
        n_exhausted = app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="exhausted", payload={"summary": "done"}, origin="planner"))["id"]
        n_fact = app.state.exploration.create_node(
            tid, NodeWrite(kind="fact", state="confirmed",
                           payload={"summary": "blocked fact", "outcome": "blocked",
                                    "revisit_condition": "new evidence", "evidence": "obs-1"},
                           origin="worker"))["id"]
        n_invented = 999999

        def wait(ids):
            return PlannerDraft(decision="wait", done=True, intents=[], proofs=[],
                                wait=WaitDraft(prerequisite_ids=ids, reason="等待前置"),
                                reason="", todos=[], history_query="", history_offset=0, detail_node_ids=[])
        repo.apply_plan(wait([n_future]))
        repo.apply_plan(wait([n_paused]))
        repo.apply_plan(wait([n_fact]))
        # 注册成功不等于已满足：future/paused/blocked fact 都应继续等待。
        assert repo.wait_satisfied([n_future]) is False
        assert repo.wait_satisfied([n_paused]) is False
        assert repo.wait_satisfied([n_fact]) is False
        for bad in ([n_exhausted], [n_invented], []):
            with pytest.raises(ArtexError):
                repo.apply_plan(wait(bad))
        # 前置状态解除后等待才满足。
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "resumed"},
                           origin="planner"))
        with app.state.database.connect() as conn:
            conn.execute("UPDATE exploration_nodes SET state='done' WHERE id=%s", (n_future,))
            conn.execute("UPDATE exploration_nodes SET state='running' WHERE id=%s", (n_paused,))
            conn.execute("UPDATE exploration_nodes SET state='dismissed' WHERE id=%s", (n_fact,))
        assert repo.wait_satisfied([n_future]) is True
        assert repo.wait_satisfied([n_paused]) is True
        assert repo.wait_satisfied([n_fact]) is True


def test_scheduled_intent_is_not_claimable_until_due(database_dsn):
    from datetime import datetime, timedelta, timezone
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "定时工作", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        due = datetime.now(timezone.utc) + timedelta(seconds=0.6)
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open",
                           payload={"summary": "未来工作", "not_before": due.isoformat()},
                           origin="planner"))
        assert repo.has_work() is True
        assert repo.claim_next("owner-test") is None
        delay = repo.next_work_delay()
        assert delay is not None and 0 < delay <= 2.0
        item = None
        deadline = monotonic() + 5
        while monotonic() < deadline:
            item = repo.claim_next("owner-test")
            if item is not None:
                break
            sleep(0.05)
        assert item is not None and item.summary == "未来工作"


def test_engine_wakes_scheduled_intent_when_due(database_dsn):
    from datetime import datetime, timedelta, timezone
    db = Database(database_dsn)
    base = _provider_factory()

    def factory(profile, request_id):
        p = base(profile, request_id)
        original = p._send
        async def send(key, request, schema):
            if request.output is PlannerDraft:
                draft = PlannerDraft(decision="progress", done=True, intents=[], proofs=[],
                                     wait=WaitDraft(prerequisite_ids=[], reason=""),
                                     reason="等待定时工作", todos=[], history_query="", history_offset=0, detail_node_ids=[])
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            return await original(key, request, schema)
        p._send = send
        return p

    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None,
            planner=PlannerAgent(repo, provider_factory=factory),
            worker=WorkerAgent(repo, provider_factory=factory,
                               evidence_verifier=lambda item, summary, payload, observations: {
                                   "accepted": payload == {"ok": True} and bool(observations),
                                   "provenance": "observed", "confidence": "observed"},
                               observation_tool=lambda request, item: {"value": "observed"}),
            artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "定时执行", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "定时目标"}, origin="goals"))
        due = datetime.now(timezone.utc) + timedelta(seconds=0.6)
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open",
                           payload={"summary": "到期自动执行", "not_before": due.isoformat()},
                           origin="planner"))
        app.state.tasks.control(tid, "start")
        deadline = monotonic() + 8
        state = "open"
        while monotonic() < deadline:
            with app.state.database.connect() as conn:
                row = conn.execute(
                    "SELECT state FROM exploration_nodes WHERE exploration_id=%s AND kind='intent'",
                    (task["exploration_id"],)).fetchone()
                state = row["state"] if row else ""
            if state == "done":
                break
            sleep(0.05)
        assert state == "done", state


def test_worker_cancel_persists_intermediate_stats(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "Worker 取消统计", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "取消前写 Fact"}, origin="planner"))
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        item = repo.claim_next("owner-test")
        assert item is not None

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            calls = []
            async def send(key, request, schema):
                calls.append(1)
                if len(calls) == 1:
                    draft = WorkerAnswerDraft(action="record_fact", summary="中间事实",
                                              payload_json='{"ok": true}', observation_request="", reason="")
                    return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                                  "stop", TokenUsage(1, 1), p.config.model)
                await asyncio.sleep(60)
            p._send = send
            return p
        worker = WorkerAgent(
            repo, provider_factory=factory, max_turns=3,
            evidence_verifier=lambda item, summary, payload, observations: {
                "accepted": payload == {"ok": True}, "provenance": "observed",
                "confidence": "observed"})

        async def run_and_cancel():
            task = asyncio.create_task(worker.execute(item))
            for _ in range(100):
                await asyncio.sleep(0.05)
                with app.state.database.connect() as conn:
                    n = conn.execute(
                        "SELECT count(*) AS n FROM exploration_nodes WHERE exploration_id=%s "
                        "AND kind='fact'", (task_exploration[0],)).fetchone()["n"]
                if n:
                    break
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        task_exploration = [task["exploration_id"]]
        asyncio.run(run_and_cancel())
        settlement = repo.latest_settlement(item.intent_id)
        assert settlement["reason"] == "worker_cancelled"
        assert settlement["counts"]["facts"] == 1


def test_claim_next_filters_schedule_before_limit(database_dsn):
    from datetime import datetime, timedelta, timezone
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "调度饥饿", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        future_dt = datetime.now(timezone.utc) + timedelta(hours=1)
        future = future_dt.isoformat()
        for i in range(25):
            app.state.exploration.create_node(
                tid, NodeWrite(kind="intent", state="open",
                               payload={"summary": f"future-{i}", "not_before": future},
                               priority=10, origin="planner"))
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "ready-low"},
                           priority=1, origin="planner"))
        item = repo.claim_next("owner-test")
        assert item is not None and item.summary == "ready-low"


def test_malformed_schedule_rejected_without_crash(database_dsn):
    from datetime import datetime, timedelta, timezone
    from pentora.tasks.lifecycle import InvalidConfiguration
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "异常时间", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        now = datetime.now(timezone.utc)
        future = now + timedelta(minutes=5)
        unix = int(future.timestamp()) + (1 if future.microsecond else 0)
        naive = future.replace(tzinfo=None).isoformat()

        # 写入层规范化：缺 unix / float / string 都由服务派生整数 unix。
        for label, extra in (("missing", {}), ("float", {"not_before_unix": float(unix)}),
                             ("string", {"not_before_unix": str(unix)})):
            payload = {"summary": label, "not_before": future.isoformat(), **extra}
            node = app.state.exploration.create_node(
                tid, NodeWrite(kind="intent", state="open", payload=payload, origin="planner"))
            stored = node["payload"]
            expected = int(datetime.fromisoformat(stored["not_before"].replace("Z", "+00:00")).timestamp())
            expected += 1 if datetime.fromisoformat(stored["not_before"].replace("Z", "+00:00")).microsecond else 0
            assert isinstance(stored["not_before_unix"], int)
            assert stored["not_before_unix"] == expected
            repo.apply_plan(PlannerDraft(
                decision="wait", done=True, intents=[], proofs=[],
                wait=WaitDraft(prerequisite_ids=[node["id"]], reason="规范化后合法"),
                reason="", todos=[], history_query="", history_offset=0, detail_node_ids=[]))
        # 写入层拒绝无时区时间。
        with pytest.raises(InvalidConfiguration):
            app.state.exploration.create_node(
                tid, NodeWrite(kind="intent", state="open",
                               payload={"summary": "naive", "not_before": naive},
                               origin="planner"))
        # 绕过写入层的存量异常数据：等待校验拒绝，Worker 领取不抛 naive/aware 异常。
        legacy = app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open",
                           payload={"summary": "legacy", "not_before": future.isoformat()},
                           origin="planner"))["id"]
        stale = app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open",
                           payload={"summary": "stale-naive", "not_before": future.isoformat()},
                           priority=100, origin="planner"))["id"]
        stale_naive = (now - timedelta(minutes=1)).replace(tzinfo=None).isoformat()
        with app.state.database.connect() as conn:
            conn.execute("UPDATE exploration_nodes SET payload = payload || %s::jsonb WHERE id=%s",
                         (json.dumps({"not_before": naive}), legacy))
            conn.execute("UPDATE exploration_nodes SET payload = payload || %s::jsonb WHERE id=%s",
                         (json.dumps({"not_before": stale_naive,
                                      "not_before_unix": int((now - timedelta(minutes=1)).timestamp())}), stale))
        with pytest.raises(ArtexError):
            repo.apply_plan(PlannerDraft(
                decision="wait", done=True, intents=[], proofs=[],
                wait=WaitDraft(prerequisite_ids=[legacy], reason="异常存量"), reason="", todos=[], history_query="", history_offset=0, detail_node_ids=[]))
        item = repo.claim_next("owner-test")
        assert item is None


def test_artex_workflow_factory_provides_default_worker_dependencies(database_dsn):
    from pentora.server.engine import artex_workflow_factory
    factory = artex_workflow_factory(provider_factory=_provider_factory())
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=factory)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "默认装配端到端", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.tasks.control(tid, "start")
        task = _terminal(app.state.tasks, tid)
        assert task["status"] == "completed", task


def test_expired_claim_is_reclaimed_as_open(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "过期回收", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "重领"}, origin="planner"))
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        first = repo.claim_next("owner-a")
        assert first is not None
        with app.state.database.connect() as conn:
            conn.execute(
                "UPDATE exploration_nodes SET last_heartbeat_at = now() - interval '1 hour' WHERE id=%s",
                (first.intent_id,))
        second = repo.claim_next("owner-b")
        assert second is not None and second.intent_id == first.intent_id
        assert second.owner == "owner-b" and second.token != first.token


def test_planning_history_reaches_beyond_recent_fact_window(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "历史检索", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        ids = []
        for i in range(101):
            node = app.state.exploration.create_node(
                tid, NodeWrite(kind="fact", state="confirmed",
                               payload={"summary": f"f{i}", "provenance": "observed",
                                        "confidence": "observed", "source": "mock"},
                               origin="worker"))
            ids.append(node["id"])
        _, _, recent = repo.snapshot()
        assert len(recent) == 50 and ids[0] not in {f.node_id for f in recent}
        history = repo.planning_history()
        assert history["fact_total"] == 101
        assert len(history["oldest_facts"]) == 5
        assert history["oldest_facts"][0]["fact_id"] == ids[0]
        # 中间窗口 id 50 不在预加载指针中，但可通过分页/关键词检索。
        assert ids[50] not in {f["fact_id"] for f in history["oldest_facts"]}
        page = repo.planning_history_page(offset=50, limit=10, query="")
        assert ids[50] in {f["fact_id"] for f in page["facts"]}
        searched = repo.planning_history_page(offset=0, limit=10, query="f100")
        assert ids[100] in {f["fact_id"] for f in searched["facts"]}


def test_planner_model_timeout_persists_retrying_progress(database_dsn):
    from pentora.agent.artex.models import TriggerEvent
    from pentora.llm.models import LLMError
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "规划异常恢复", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "恢复目标"}, origin="goals"))
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                raise LLMError("timeout", "transport")
            p._send = send
            return p
        planner = PlannerAgent(repo, provider_factory=factory)
        result = asyncio.run(planner.plan_round((TriggerEvent("start"),)))
        assert result.kind == "wait" and result.reason_code == "planning_retrying"
        assert result.delay_seconds == 30
        progress = repo.get_planner_progress()
        assert progress["state"] == "retrying"
        assert progress["failures"] == 1
        assert progress["next_check_at"] is not None


def test_planning_review_pauses_instead_of_failing(database_dsn):
    db = Database(database_dsn)
    def factory(profile, request_id):
        p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
        async def send(key, request, schema):
            draft = PlannerDraft(decision="review", done=True, intents=[], proofs=[],
                                 wait=WaitDraft(prerequisite_ids=[], reason=""),
                                 reason="需要人工确认范围", todos=[], history_query="", history_offset=0, detail_node_ids=[])
            return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                          "stop", TokenUsage(1, 1), p.config.model)
        p._send = send
        return p
    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=PlannerAgent(repo, provider_factory=factory),
            worker=WorkerAgent(repo, provider_factory=factory), artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "人工复核", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "人工确认"}, origin="goals"))
        app.state.tasks.control(tid, "start")
        task = _terminal(app.state.tasks, tid)
        assert task["status"] == "interrupted", task
        assert task["end_reason"] == "planning_review", task


def test_default_verifier_rejects_ungrounded_numeric_claim():
    from types import SimpleNamespace
    from pentora.agent.artex.defaults import local_evidence_verifier, local_observation_tool
    item = SimpleNamespace(intent_id=1, summary="核对仓库图书数量", payload={})
    observation = local_observation_tool("查看上下文", item)
    observations = [{"request": "查看上下文", "observation": observation}]
    bad = local_evidence_verifier(item, "仓库中恰有987654册图书", {"ok": True}, observations)
    assert bad["accepted"] is False
    bad_text = local_evidence_verifier(item, "仓库中恰有红色绘本", {"ok": True}, observations)
    assert bad_text["accepted"] is False
    bad_payload = local_evidence_verifier(item, "核对仓库图书数量", {"ok": True, "count": 987654}, observations)
    assert bad_payload["accepted"] is False
    ok = local_evidence_verifier(item, "核对仓库图书数量", {"ok": True}, observations)
    assert ok["accepted"] is True


def test_worker_model_retry_uses_new_request_id(database_dsn):
    from pentora.llm.models import LLMError
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "Worker 重试", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "重试工作"}, origin="planner"))
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        item = repo.claim_next("owner-test")
        assert item is not None
        calls = []
        prompts = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(key)
                prompts.append(json.loads(request.messages[-1].content))
                if len(calls) == 1:
                    raise LLMError("timeout", "transport")
                if len(calls) == 2:
                    draft = WorkerAnswerDraft(action="observe", summary="",
                                              payload_json="", observation_request="读取",
                                              reason="")
                else:
                    draft = WorkerAnswerDraft(action="answer", summary="重试完成",
                                              payload_json='{"ok": true}', observation_request="", reason="")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p
        worker = WorkerAgent(
            repo, provider_factory=factory, max_model_retries=2, max_turns=1,
            observation_tool=lambda request, item: {"value": "ok"},
            evidence_verifier=lambda item, summary, payload, observations: {
                "accepted": payload == {"ok": True} and bool(observations),
                "provenance": "observed", "confidence": "observed"})
        result = asyncio.run(worker.execute(item))
        assert result.state == "done"
        assert len(calls) == 3 and calls[0] != calls[1]
        assert calls[2].endswith(".1")
        assert prompts[2]["wrapup"] is True


def test_kill_single_worker_does_not_fail_task(database_dsn):
    db = Database(database_dsn)
    planner_factory = _provider_factory()

    def sleeping_factory(profile, request_id):
        p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
        async def send(key, request, schema):
            await asyncio.sleep(60)
        p._send = send
        return p

    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=PlannerAgent(repo, provider_factory=planner_factory),
            worker=WorkerAgent(repo, provider_factory=sleeping_factory), artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "单 Worker 停止", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "继续运行目标"}, origin="goals"))
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "保留的后续工作"}, origin="planner"))
        app.state.tasks.control(tid, "start")
        running = None
        deadline = monotonic() + 8
        while monotonic() < deadline:
            with app.state.database.connect() as conn:
                running = conn.execute(
                    "SELECT id,state FROM exploration_nodes WHERE exploration_id=(SELECT exploration_id FROM tasks WHERE id=%s) "
                    "AND kind='intent' AND state='running'", (tid,)).fetchone()
            if running:
                break
            sleep(0.05)
        assert running is not None
        response = client.post(f"/api/tasks/{tid}/main/control",
                               json={"action": "kill_work", "intent_id": running["id"],
                                     "reason": "单工停止测试"})
        response.raise_for_status()
        assert response.json()["applied"] is True
        deadline = monotonic() + 4
        state = "running"
        while monotonic() < deadline:
            with app.state.database.connect() as conn:
                row = conn.execute("SELECT state FROM exploration_nodes WHERE id=%s",
                                   (running["id"],)).fetchone()
                state = row["state"] if row else ""
            if state == "stopped":
                break
            sleep(0.05)
        assert state == "stopped"
        after = app.state.tasks.detail(tid)
        assert after["status"] == "running", after
        app.state.tasks.control(tid, "stop", "cleanup")


def test_long_task_history_stays_within_context_limit(database_dsn):
    from pentora.agent.artex.models import TriggerEvent
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        long_description = "任务说明与操作约束必须完整传递" * 80
        created = client.post("/api/tasks", json={
            "goal": "长任务上下文", "description": long_description, "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "长任务"}, origin="goals"))
        long_text = "这是一条用于验证长任务上下文压缩的历史事实摘要" * 20
        ids = []
        for i in range(501):
            node = app.state.exploration.create_node(
                tid, NodeWrite(kind="fact", state="confirmed",
                               payload={"summary": f"{long_text}-{i}", "provenance": "observed",
                                        "confidence": "observed", "source": "mock"},
                               origin="worker"))
            ids.append(node["id"])
        for i in range(100):
            app.state.exploration.create_node(
                tid, NodeWrite(kind="intent", state="open",
                               payload={"summary": f"{long_text}-intent-{i}"}, origin="planner"))
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        calls = []
        prompts = []
        todos_payload = [TodoDraft(id=f"t{i}", text=f"长任务待办事项{i}-" + "核对记录" * 20,
                                   done=False, status="pending") for i in range(32)]

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(key)
                prompts.append(json.loads(request.messages[-1].content))
                if len(calls) == 1:
                    draft = PlannerDraft(decision="progress", done=False, intents=[], proofs=[],
                                         wait=WaitDraft(prerequisite_ids=[], reason=""),
                                         reason="继续规划", todos=todos_payload,
                                         history_query="", history_offset=0,
                                         detail_node_ids=[ids[50]])
                else:
                    draft = PlannerDraft(decision="review", done=True, intents=[], proofs=[],
                                         wait=WaitDraft(prerequisite_ids=[], reason=""),
                                         reason="上下文可读", todos=todos_payload,
                                         history_query="", history_offset=0, detail_node_ids=[])
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p
        planner = PlannerAgent(repo, provider_factory=factory)
        result = asyncio.run(planner.plan_round((TriggerEvent("start"),)))
        assert result.kind == "review"
        assert len(calls) == 2, (result, len(calls))
        assert all(p["_context"]["used_bytes"] <= p["_context"]["budget_bytes"] for p in prompts)
        # 上一轮返回的 Todo 已变成本地 dict；下一轮仍必须完整、无损地提供给模型。
        assert prompts[0]["todos"] == []
        assert len(prompts[1]["todos"]) == 32
        assert [t["id"] for t in prompts[1]["todos"]] == [f"t{i}" for i in range(32)]
        assert prompts[1]["todos"][0]["text"] == todos_payload[0].text
        assert prompts[0]["task"]["description"] == long_description
        assert prompts[1]["task"]["description"] == long_description
        # Planner 主动请求的节点详情应优先保留。
        assert ids[50] in {d["node_id"] for d in prompts[1]["node_details"]}
        assert "node_details" not in prompts[1]["_context"]["dropped"]


def test_prove_goal_rejects_fact_without_activity_provenance(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "证据 fail-closed", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        goal = app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "需要真实证据"}, origin="human"))
        fact = app.state.exploration.create_node(
            tid, NodeWrite(kind="fact", state="confirmed",
                           payload={"summary": "模型自称观察", "provenance": "observed",
                                    "confidence": "observed", "source": "mock"}, origin="worker"))
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        with pytest.raises(ArtexError):
            repo.prove_goal(goal["id"], fact["id"], "没有 activity 绑定")
        assert repo.goals_met() is False


def test_core_context_assembler_compresses_then_drops():
    from pentora.agent.core.context_assembly import ContextAssembler, ContextSection
    sections = [
        ContextSection("essential", 0, ({"x": "重要"},), essential=True),
        ContextSection("high", 10, ({"text": "长文本" * 40}, {"text": "短"},)),
        ContextSection("low", 30, ({"text": "低优先级" * 60}, {})),
    ]
    result = ContextAssembler(500).build(sections, reserve=0)
    assert result.stats["used_bytes"] <= result.stats["budget_bytes"]
    assert len(json.dumps(result.payload, ensure_ascii=False, separators=(",", ":")).encode()) == result.stats["used_bytes"]
    assert result.payload["essential"] == {"x": "重要"}
    assert result.payload["_context"]["compression"].get("low") == 1 or "low" in result.payload["_context"]["dropped"]
    # 高优先级(10)必须先于低优先级(30)保留；低优先级先被压缩/丢弃。
    assert "high" not in result.payload["_context"]["dropped"]


def test_core_context_assembler_essential_overflow_is_controlled():
    from pentora.agent.core.context_assembly import ContextAssembler, ContextBudgetError, ContextSection
    sections = [ContextSection("essential", 0, ({"text": "x" * 1000},), essential=True)]
    with pytest.raises(ContextBudgetError):
        ContextAssembler(300).build(sections, reserve=0)


def test_planner_no_progress_threshold_becomes_needs_attention(database_dsn):
    db = Database(database_dsn)
    calls = []

    def factory(profile, request_id):
        p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
        async def send(key, request, schema):
            calls.append(key)
            draft = PlannerDraft(decision="progress", done=True, intents=[], proofs=[],
                                 wait=WaitDraft(prerequisite_ids=[], reason=""),
                                 reason="空规划", todos=[],
                                 history_query="", history_offset=0, detail_node_ids=[])
            return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                          "stop", TokenUsage(1, 1), p.config.model)
        p._send = send
        return p
    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=PlannerAgent(repo, provider_factory=factory),
            worker=WorkerAgent(repo, provider_factory=factory), artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "连续无进展", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "无进展目标"}, origin="goals"))
        app.state.tasks.control(tid, "start")
        after = _terminal(app.state.tasks, tid)
        assert after["status"] == "interrupted", after
        assert after["end_reason"] == "planning_needs_attention", after
        assert len(calls) == 3
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        progress = repo.get_planner_progress()
        assert progress["state"] == "needs_attention" and progress["failures"] == 3


def test_stale_worker_result_after_claim_takeover_is_discarded(database_dsn):
    db = Database(database_dsn)
    base_planner_factory = _provider_factory()
    planner_prompts = []

    def planner_factory(profile, request_id):
        p = base_planner_factory(profile, request_id)
        original = p._send
        async def send(key, request, schema):
            if request.output is PlannerDraft:
                planner_prompts.append(json.loads(request.messages[-1].content))
            return await original(key, request, schema)
        p._send = send
        return p

    def worker_factory(profile, request_id):
        p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
        async def send(key, request, schema):
            await asyncio.sleep(6.0)
            draft = WorkerAnswerDraft(action="observe", summary="",
                                      payload_json="", observation_request="读取",
                                      reason="")
            return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                          "stop", TokenUsage(1, 1), p.config.model)
        p._send = send
        return p

    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=PlannerAgent(repo, provider_factory=planner_factory),
            worker=WorkerAgent(repo, provider_factory=worker_factory,
                               observation_tool=lambda request, item: {"value": "ok"}),
            artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "领取权转移", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "转移目标"}, origin="goals"))
        app.state.tasks.control(tid, "start")
        running = None
        deadline = monotonic() + 8
        while monotonic() < deadline:
            with app.state.database.connect() as conn:
                running = conn.execute(
                    "SELECT id,state FROM exploration_nodes WHERE exploration_id=(SELECT exploration_id FROM tasks WHERE id=%s) "
                    "AND kind='intent' AND state='running'", (tid,)).fetchone()
            if running:
                break
            sleep(0.05)
        assert running is not None
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        with app.state.database.connect() as conn:
            conn.execute("UPDATE exploration_nodes SET last_heartbeat_at=now()-interval '1 hour' WHERE id=%s",
                         (running["id"],))
        takeover = repo.claim_next("new-owner")
        assert takeover is not None and takeover.intent_id == running["id"]
        # 心跳先发现 claim 失效并取消 Worker；事件 detail 必须明确是 claim_lost。
        deadline = monotonic() + 6
        seen_claim_lost = False
        while monotonic() < deadline:
            for prompt in planner_prompts:
                if any(t.get("detail") == "claim_lost" for t in prompt.get("triggers", [])):
                    seen_claim_lost = True
                    break
            if seen_claim_lost:
                break
            sleep(0.05)
        assert seen_claim_lost is True
        assert app.state.tasks.detail(tid)["status"] == "running"
        app.state.tasks.control(tid, "stop", "cleanup")


def test_planning_interrupted_can_resume_and_complete(database_dsn):
    db = Database(database_dsn)
    base_factory = _provider_factory()
    planning_calls = []

    def factory(profile, request_id):
        p = base_factory(profile, request_id)
        original = p._send
        async def send(key, request, schema):
            if request.output is PlannerDraft:
                planning_calls.append(key)
                if len(planning_calls) <= 3:
                    draft = PlannerDraft(decision="progress", done=True, intents=[], proofs=[],
                                         wait=WaitDraft(prerequisite_ids=[], reason=""),
                                         reason="空规划", todos=[],
                                         history_query="", history_offset=0, detail_node_ids=[])
                    return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                                  "stop", TokenUsage(1, 1), p.config.model)
            return await original(key, request, schema)
        p._send = send
        return p

    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=PlannerAgent(repo, provider_factory=factory),
            worker=WorkerAgent(repo, provider_factory=factory,
                               evidence_verifier=lambda item, summary, payload, observations: {
                                   "accepted": payload == {"ok": True} and bool(observations),
                                   "provenance": "observed", "confidence": "observed"},
                               observation_tool=lambda request, item: {"value": "observed"}),
            artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "恢复后完成", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "恢复目标"}, origin="goals"))
        app.state.tasks.control(tid, "start")
        interrupted = _terminal(app.state.tasks, tid)
        assert interrupted["status"] == "interrupted", interrupted
        assert interrupted["end_reason"] == "planning_needs_attention", interrupted
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        progress = repo.get_planner_progress()
        assert progress["state"] == "needs_attention" and progress["failures"] == 3
        resumed = app.state.tasks.control(tid, "resume")
        assert resumed.status == "running"
        final = _terminal(app.state.tasks, tid)
        assert final["status"] == "completed", final
        assert len(planning_calls) >= 4
        progress = repo.get_planner_progress()
        assert progress["failures"] == 0


def test_future_work_does_not_block_planner_recovery(database_dsn):
    from datetime import datetime, timedelta, timezone
    db = Database(database_dsn)
    calls = []

    def factory(profile, request_id):
        p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
        async def send(key, request, schema):
            calls.append(key)
            draft = PlannerDraft(decision="progress", done=True, intents=[], proofs=[],
                                 wait=WaitDraft(prerequisite_ids=[], reason=""),
                                 reason="空规划", todos=[],
                                 history_query="", history_offset=0, detail_node_ids=[])
            return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                          "stop", TokenUsage(1, 1), p.config.model)
        p._send = send
        return p

    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=None, planner=PlannerAgent(repo, provider_factory=factory),
            worker=WorkerAgent(repo, provider_factory=factory), artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "未来工作计划恢复", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="goal", state="open", payload={"text": "未来目标"}, origin="goals"))
        due = datetime.now(timezone.utc) + timedelta(hours=1)
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open",
                           payload={"summary": "一小时后执行", "not_before": due.isoformat()},
                           origin="planner"))
        app.state.tasks.control(tid, "start")
        deadline = monotonic() + 5
        while monotonic() < deadline and len(calls) < 2:
            sleep(0.05)
        assert len(calls) >= 2
        assert app.state.tasks.detail(tid)["status"] in ("running", "interrupted")
        app.state.tasks.control(tid, "stop", "cleanup")


def test_kill_intent_sets_completed_at_and_clears_reason(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "停止字段", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        node = app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "待停止"}, origin="planner"))
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        assert repo.kill_intent(node["id"], "直接停止") is True
        with app.state.database.connect() as conn:
            row = conn.execute(
                "SELECT state,blocked_reason,completed_at,unclaim_token FROM exploration_nodes WHERE id=%s",
                (node["id"],)).fetchone()
            assert row["state"] == "stopped"
            assert row["blocked_reason"] is None
            assert row["completed_at"] is not None
            assert row["unclaim_token"] is None


def test_goals_extracts_constraints_and_dedupes(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "核对仓库图书清单", "description": "仅测试 library.example.org，禁止扫描 other.example.org",
            "timeout_seconds": 30,
            "constraints": [{"kind": "deny", "text": "不要触碰 other.example.org"}],
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        calls = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(key)
                draft = GoalsDraft(
                    constraints=[
                        ConstraintDraft(kind="allow", text="仅测试 library.example.org"),
                        ConstraintDraft(kind="deny", text="不要触碰 other.example.org"),
                        ConstraintDraft(kind="deny", text="禁止写入生产环境"),
                    ],
                    scopes=[ScopeDraft(kind="subdomain", value="sub.library.example.org",
                                       reason="原文仅提到 library.example.org 的主机范围")],
                    goals=[GoalItemDraft(text="确认仓库图书清单完整且可核对", vulnclass="")],
                    reason="约束与最终交付")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(2, 1), p.config.model)
            p._send = send
            return p
        agent = GoalsAgent(repo, provider_factory=factory)
        ids = asyncio.run(agent.decompose())
        assert len(ids) == 1 and agent.attempts == 1 and agent.error == ""
        with app.state.database.connect() as conn:
            constraints = conn.execute(
                "SELECT kind,text,origin FROM task_constraints WHERE exploration_id=%s ORDER BY id",
                (task["exploration_id"],)).fetchall()
            assert [(r["kind"], r["text"]) for r in constraints] == [
                ("deny", "不要触碰 other.example.org"),
                ("allow", "仅测试 library.example.org"),
                ("deny", "禁止写入生产环境"),
            ]
            assert constraints[1]["origin"] == "goals" and constraints[2]["origin"] == "goals"
            scopes = conn.execute(
                "SELECT kind,domain,source,approved_by_operator,expanded FROM task_scope "
                "WHERE task_id=%s AND domain=%s", (tid, "sub.library.example.org")).fetchall()
            assert len(scopes) == 1
            assert scopes[0]["source"] == "agent" and scopes[0]["approved_by_operator"] is False
            # 既有声明是精确 subdomain library.example.org，不含 sub.library... → expanded=true。
            assert scopes[0]["expanded"] is True
            spawns = conn.execute(
                "SELECT e.src_id,e.dst_id,n.state AS src_state FROM exploration_edges e "
                "JOIN exploration_nodes n ON n.id=e.src_id WHERE e.exploration_id=%s AND e.rel='spawns'",
                (task["exploration_id"],)).fetchall()
            assert len(spawns) == 1 and spawns[0]["src_state"] == "origin"
            assert spawns[0]["dst_id"] == ids[0]


def test_goals_contract_retries_once_and_keeps_constraints(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "核对仓库", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        calls = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(key)
                if len(calls) == 1:
                    draft = GoalsDraft(constraints=[ConstraintDraft(kind="deny", text="禁止写入生产环境")],
                                       scopes=[], goals=[], reason="先提取约束")
                else:
                    draft = GoalsDraft(constraints=[], scopes=[],
                                       goals=[GoalItemDraft(text="核对仓库最终结果", vulnclass="")],
                                       reason="重试提交目标")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(2, 1), p.config.model)
            p._send = send
            return p
        agent = GoalsAgent(repo, provider_factory=factory)
        ids = asyncio.run(agent.decompose())
        assert len(ids) == 1 and agent.attempts == 2 and agent.error == ""
        assert len(calls) == 2
        with app.state.database.connect() as conn:
            rows = conn.execute("SELECT kind,text FROM task_constraints WHERE exploration_id=%s",
                                (task["exploration_id"],)).fetchall()
            assert [(r["kind"], r["text"]) for r in rows] == [("deny", "禁止写入生产环境")]


def test_goals_contract_failure_after_retry(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "无法分解", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        calls = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(key)
                draft = GoalsDraft(constraints=[], scopes=[], goals=[], reason="纯文本未提交")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(2, 1), p.config.model)
            p._send = send
            return p
        agent = GoalsAgent(repo, provider_factory=factory)
        assert asyncio.run(agent.decompose()) == ()
        assert agent.attempts == 2 and agent.error == "goals_contract"
        assert len(calls) == 2
        with app.state.database.connect() as conn:
            assert conn.execute("SELECT count(*) AS n FROM exploration_nodes WHERE exploration_id=%s AND kind='goal'",
                                (task["exploration_id"],)).fetchone()["n"] == 0


def test_goals_plain_text_output_triggers_strict_retry(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "普通文本重试", "description": "任务说明：仅核对仓库全部图书，不得写入",
            "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        calls = []
        prompts = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(key)
                prompts.append(request.messages[-1].content)
                if len(calls) == 1:
                    return _Reply("我会先分析，然后调用 set_goals 工具。", "stop",
                                  TokenUsage(1, 1), p.config.model)
                draft = GoalsDraft(constraints=[], scopes=[],
                                   goals=[GoalItemDraft(text="普通文本重试后的最终目标", vulnclass="")],
                                   reason="重试成功")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p
        agent = GoalsAgent(repo, provider_factory=factory)
        ids = asyncio.run(agent.decompose())
        assert len(ids) == 1 and agent.attempts == 2 and agent.error == ""
        assert len(calls) == 2
        assert "普通文本重试" in prompts[1] and "任务说明" in prompts[1]


def test_manual_goal_addition_does_not_mark_goals_initialized(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "原始任务目标", "description": "原始任务说明",
            "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        # 人工在启动前补充 Goal：走普通 set_goals，不应写初始化完成标记。
        repo.set_goals([("人工补充目标", "")])
        assert repo.goals_were_initialized() is False
        calls = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(key)
                draft = GoalsDraft(constraints=[], scopes=[],
                                   goals=[GoalItemDraft(text="GoalAgent 分解目标", vulnclass="")],
                                   reason="仍应执行初始化分解")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(2, 1), p.config.model)
            p._send = send
            return p
        agent = GoalsAgent(repo, provider_factory=factory)
        ids = asyncio.run(agent.decompose())
        assert len(ids) == 1 and len(calls) == 1
        assert repo.goals_were_initialized() is True
        with app.state.database.connect() as conn:
            goals = conn.execute(
                "SELECT payload->>'text' AS text FROM exploration_nodes "
                "WHERE exploration_id=%s AND kind='goal' ORDER BY id", (task["exploration_id"],)).fetchall()
            assert [g["text"] for g in goals] == ["人工补充目标", "GoalAgent 分解目标"]
            activity_kinds = [r["kind"] for r in conn.execute(
                "SELECT kind FROM activity WHERE exploration_id=%s AND kind IN ('goals_initialized','goals_added') ORDER BY id",
                (task["exploration_id"],)).fetchall()]
            assert activity_kinds == ["goals_added", "goals_initialized"]


def test_goal_constraints_do_not_revoke_authorization(database_dsn):
    db = Database(database_dsn)
    base_factory = _provider_factory()

    def goals_factory(profile, request_id):
        p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
        async def send(key, request, schema):
            draft = GoalsDraft(constraints=[ConstraintDraft(kind="deny", text="禁止写入生产环境")],
                               scopes=[],
                               goals=[GoalItemDraft(text="完成本地材料核对", vulnclass="")],
                               reason="提取约束并分解")
            return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                          "stop", TokenUsage(1, 1), p.config.model)
        p._send = send
        return p

    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=GoalsAgent(repo, provider_factory=goals_factory),
            planner=PlannerAgent(repo, provider_factory=base_factory),
            worker=WorkerAgent(repo, provider_factory=base_factory,
                               evidence_verifier=lambda item, summary, payload, observations: {
                                   "accepted": payload == {"ok": True} and bool(observations),
                                   "provenance": "observed", "confidence": "observed"},
                               observation_tool=lambda request, item: {"value": "observed"}),
            artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "约束同步", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.tasks.control(tid, "start")
        task = _terminal(app.state.tasks, tid)
        assert task["status"] == "completed", task
        with app.state.database.connect() as conn:
            rows = conn.execute("SELECT kind,text,origin FROM task_constraints WHERE exploration_id=%s",
                                (task["exploration_id"],)).fetchall()
            assert any(r["kind"] == "deny" and r["origin"] == "goals"
                       and r["text"] == "禁止写入生产环境" for r in rows)


def test_worker_waits_for_goalagent_before_claiming(database_dsn):
    db = Database(database_dsn)
    base_factory = _provider_factory()
    events = []

    def goals_factory(profile, request_id):
        p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
        async def send(key, request, schema):
            events.append("goals_start")
            await asyncio.sleep(1.0)
            draft = GoalsDraft(constraints=[], scopes=[],
                               goals=[GoalItemDraft(text="初始化完成后的目标", vulnclass="")],
                               reason="慢目标分解")
            events.append("goals_done")
            return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                          "stop", TokenUsage(1, 1), p.config.model)
        p._send = send
        return p

    def worker_factory(profile, request_id):
        p = base_factory(profile, request_id)
        original = p._send
        async def send(key, request, schema):
            if request.output is WorkerAnswerDraft:
                events.append("worker")
            return await original(key, request, schema)
        p._send = send
        return p

    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=GoalsAgent(repo, provider_factory=goals_factory),
            planner=PlannerAgent(repo, provider_factory=base_factory),
            worker=WorkerAgent(repo, provider_factory=worker_factory,
                               evidence_verifier=lambda item, summary, payload, observations: {
                                   "accepted": payload == {"ok": True} and bool(observations),
                                   "provenance": "observed", "confidence": "observed"},
                               observation_tool=lambda request, item: {"value": "observed"}),
            artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "Worker 启动顺序", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.exploration.create_node(
            tid, NodeWrite(kind="intent", state="open", payload={"summary": "预置待处理工作"}, origin="planner"))
        app.state.tasks.control(tid, "start")
        task = _terminal(app.state.tasks, tid)
        assert task["status"] == "completed", task
        assert "worker" in events and events.index("goals_done") < events.index("worker")


def test_goals_supports_eight_continuation_turns_before_strict_retry(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "八轮目标分解", "description": "多轮提交约束后再提交最终目标",
            "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        calls = []
        prompts = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(key)
                prompts.append(request.messages[-1].content)
                n = len(calls)
                if n <= 8:
                    draft = GoalsDraft(constraints=[ConstraintDraft(kind="deny", text=f"约束{n}")],
                                       scopes=[], goals=[], reason=f"第{n}轮先登记约束")
                else:
                    draft = GoalsDraft(constraints=[], scopes=[],
                                       goals=[GoalItemDraft(text="八轮之后提交的最终目标", vulnclass="")],
                                       reason="严格重试提交目标")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p
        agent = GoalsAgent(repo, provider_factory=factory)
        ids = asyncio.run(agent.decompose())
        assert len(ids) == 1
        assert len(calls) == 9
        assert agent.attempts == 9 and agent.error == ""
        assert all("八轮目标分解" in text for text in prompts)
        with app.state.database.connect() as conn:
            rows = conn.execute("SELECT kind,text FROM task_constraints WHERE exploration_id=%s ORDER BY id",
                                (task["exploration_id"],)).fetchall()
            assert [r["text"] for r in rows] == [f"约束{i}" for i in range(1, 9)]
            goal = conn.execute("SELECT payload->>'text' AS text FROM exploration_nodes "
                                "WHERE exploration_id=%s AND kind='goal'", (task["exploration_id"],)).fetchone()
            assert goal["text"] == "八轮之后提交的最终目标"


def test_goals_no_provider_seeds_system_raw_goal(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "无模型时保留的原始目标", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)

        def no_provider(profile, request_id):
            raise GoalProviderUnavailable("no LLM profile configured")

        agent = GoalsAgent(repo, provider_factory=no_provider)
        ids = asyncio.run(agent.decompose())
        assert len(ids) == 1 and agent.degraded is True and agent.error == ""
        assert agent.attempts == 0
        assert repo.goals_were_initialized() is True
        with app.state.database.connect() as conn:
            goal = conn.execute(
                "SELECT id,state,origin,payload FROM exploration_nodes WHERE id=%s", (ids[0],)).fetchone()
            assert goal["state"] == "open" and goal["origin"] == "system"
            assert goal["payload"]["text"] == "无模型时保留的原始目标"
            spawns = conn.execute(
                "SELECT e.src_id,e.dst_id,n.state AS src_state FROM exploration_edges e "
                "JOIN exploration_nodes n ON n.id=e.src_id WHERE e.exploration_id=%s AND e.rel='spawns'",
                (task["exploration_id"],)).fetchall()
            assert len(spawns) == 1 and spawns[0]["src_state"] == "origin"
            assert spawns[0]["dst_id"] == ids[0]
            kinds = [r["kind"] for r in conn.execute(
                "SELECT kind FROM activity WHERE exploration_id=%s ORDER BY id",
                (task["exploration_id"],)).fetchall()]
            assert "goals_fallback" in kinds and "goals_initialized" not in kinds


def test_engine_no_provider_pauses_resumable_then_completes(database_dsn):
    db = Database(database_dsn)
    base_factory = _provider_factory()
    state = {"enabled": False}

    def provider_factory(profile, request_id):
        if not state["enabled"]:
            raise GoalProviderUnavailable("no LLM provider configured")
        return base_factory(profile, request_id)

    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=GoalsAgent(repo, provider_factory=provider_factory),
            planner=PlannerAgent(repo, provider_factory=provider_factory),
            worker=WorkerAgent(repo, provider_factory=provider_factory,
                               evidence_verifier=lambda item, summary, payload, observations: {
                                   "accepted": payload == {"ok": True} and bool(observations),
                                   "provenance": "observed", "confidence": "observed"},
                               observation_tool=lambda request, item: {"value": "observed"}),
            artex=True)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=components)
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "无模型兜底后恢复并完成", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.tasks.control(tid, "start")
        paused = _terminal(app.state.tasks, tid)
        assert paused["status"] == "interrupted", paused
        assert paused["end_reason"] == "goal_model_unavailable", paused
        with app.state.database.connect() as conn:
            goal = conn.execute("SELECT state,origin,payload FROM exploration_nodes "
                                "WHERE exploration_id=%s AND kind='goal'", (paused["exploration_id"],)).fetchone()
            assert goal["state"] == "open" and goal["origin"] == "system"
            assert goal["payload"]["text"] == "无模型兜底后恢复并完成"
        # 配置模型后 Resume：原始 Goal 保留，重新进入 Planner/Worker 并完成。
        state["enabled"] = True
        app.state.tasks.control(tid, "resume")
        final = _terminal(app.state.tasks, tid)
        assert final["status"] == "completed", final


def test_goals_duplicate_constraints_do_not_count_as_progress(database_dsn):
    db = Database(database_dsn)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "重复约束不算进展", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        task = app.state.tasks.detail(tid)
        repo = ArtexRepository(db, app.state.exploration.store, tid, task["exploration_id"], 1)
        calls = []

        def factory(profile, request_id):
            p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
            async def send(key, request, schema):
                calls.append(key)
                draft = GoalsDraft(constraints=[ConstraintDraft(kind="deny", text="同一约束")],
                                   scopes=[], goals=[], reason="重复提交")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p
        agent = GoalsAgent(repo, provider_factory=factory)
        assert asyncio.run(agent.decompose()) == ()
        # 第1轮新增约束=进展；第2轮重复=无进展结束正常阶段；第3轮严格重试仍重复→contract。
        assert len(calls) == 3 and agent.attempts == 3 and agent.error == "goals_contract"
        with app.state.database.connect() as conn:
            rows = conn.execute("SELECT kind,text FROM task_constraints WHERE exploration_id=%s",
                                (task["exploration_id"],)).fetchall()
            assert [(r["kind"], r["text"]) for r in rows] == [("deny", "同一约束")]


def test_default_factory_no_model_then_bind_profile_and_resume(database_dsn, monkeypatch):
    from pentora.server.engine import default_artex_factory
    base_factory = _provider_factory()

    class FakeOpenAIProvider:
        def __new__(cls, config, api_key="", base_url=""):
            return base_factory(None, "fake-default-provider")

    monkeypatch.setattr("pentora.llm.OpenAIProvider", FakeOpenAIProvider)
    app = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1),
                     goals_factory=default_artex_factory())
    with TestClient(app, base_url="http://localhost") as client:
        with app.state.database.connect() as conn:
            pid = conn.execute(
                "INSERT INTO llm_profiles(name,format,model,base_url,api_key) "
                "VALUES ('fake','openai','mock',NULL,NULL) RETURNING id").fetchone()["id"]
        created = client.post("/api/tasks", json={
            "goal": "默认工厂无模型绑定后恢复", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.tasks.control(tid, "start")
        paused = _terminal(app.state.tasks, tid)
        assert paused["status"] == "interrupted", paused
        assert paused["end_reason"] == "goal_model_unavailable", paused
        assert paused["llm_profile_id"] is None
        patched = client.patch(f"/api/tasks/{tid}", json={"llm_profile_id": pid})
        patched.raise_for_status()
        assert patched.json()["llm_profile_id"] == pid
        app.state.tasks.control(tid, "resume")
        final = _terminal(app.state.tasks, tid)
        assert final["status"] == "completed", final
        assert final["llm_profile_id"] == pid


def test_pause_during_goalagent_blocks_planner_until_resume(database_dsn):
    db = Database(database_dsn)
    base_factory = _provider_factory()
    events = []
    app_holder = {}

    def goals_factory(profile, request_id):
        p = MockLLMProvider(ProviderConfig("mock", profile_id=1), {})
        async def send(key, request, schema):
            events.append("goals_start")
            rt = app_holder["app"].state.engine.active_runtime
            deadline = monotonic() + 5
            while rt is not None and not rt.pause_requested.is_set() and monotonic() < deadline:
                await asyncio.sleep(0.01)
            events.append("goals_return")
            draft = GoalsDraft(constraints=[], scopes=[],
                               goals=[GoalItemDraft(text="暂停期间生成的目标", vulnclass="")],
                               reason="暂停边界测试")
            return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                          "stop", TokenUsage(1, 1), p.config.model)
        p._send = send
        return p

    def planner_factory(profile, request_id):
        p = base_factory(profile, request_id)
        original = p._send
        async def send(key, request, schema):
            if request.output is PlannerDraft:
                events.append("planner")
            return await original(key, request, schema)
        p._send = send
        return p

    def components(**runtime):
        repo = ArtexRepository(db, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return __import__("pentora.engine", fromlist=["Components"]).Components(
            goals=GoalsAgent(repo, provider_factory=goals_factory),
            planner=PlannerAgent(repo, provider_factory=planner_factory),
            worker=WorkerAgent(repo, provider_factory=base_factory,
                               evidence_verifier=lambda item, summary, payload, observations: {
                                   "accepted": payload == {"ok": True} and bool(observations),
                                   "provenance": "observed", "confidence": "observed"},
                               observation_tool=lambda request, item: {"value": "observed"}),
            artex=True)
    app = create_app(settings(database_dsn),
                     engine_config=EngineConfig(workers=1, control_timeout=0.45),
                     goals_factory=components)
    app_holder["app"] = app
    with TestClient(app, base_url="http://localhost") as client:
        created = client.post("/api/tasks", json={
            "goal": "GoalAgent 期间暂停", "timeout_seconds": 30,
            "scope": [{"kind": "subdomain", "value": "library.example.org"}],
        })
        created.raise_for_status()
        tid = created.json()["id"]
        app.state.tasks.control(tid, "start")
        deadline = monotonic() + 5
        while "goals_start" not in events and monotonic() < deadline:
            sleep(0.01)
        assert "goals_start" in events
        paused = app.state.tasks.control(tid, "pause")
        assert paused.status == "paused"
        sleep(0.6)
        # GoalAgent 已完成，但暂停已确认：不得调用 Planner，也不得写入 Intent。
        assert "goals_return" in events
        assert "planner" not in events
        assert app.state.tasks.detail(tid)["status"] == "paused"
        with app.state.database.connect() as conn:
            n = conn.execute("SELECT count(*) AS n FROM exploration_nodes "
                             "WHERE exploration_id=%s AND kind='intent'",
                             (paused.exploration_id,)).fetchone()["n"]
            assert n == 0
        # Resume 后 Planner 才被放行，并最终完成任务。
        app.state.tasks.control(tid, "resume")
        final = _terminal(app.state.tasks, tid)
        assert final["status"] == "completed", final
        assert "planner" in events
