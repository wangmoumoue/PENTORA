"""ARTEX 风格 Planner/Worker + EngineRuntime 调度切片（真实 DB、Mock Provider）。"""

import asyncio
import json
import httpx
from time import monotonic, sleep

from fastapi.testclient import TestClient

from pentora.agent.artex.goals import GoalItemDraft, GoalsDraft, GoalsAgent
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
from pentora.agent.artex.repository import ArtexRepository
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
                draft = GoalsDraft(goals=[GoalItemDraft(text="自动生成的目标", vulnclass="")], reason="")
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
                        ], wait=WaitDraft(prerequisite_ids=[], reason=""), reason="prove", todos=[])
                else:
                    draft = PlannerDraft(
                        decision="progress", done=True, intents=[
                            IntentDraft(summary="核对合成材料", priority=5, parent_ids=[], asset_ids=[])
                        ], proofs=[], wait=WaitDraft(prerequisite_ids=[], reason=""), reason="dispatch", todos=[])
                text = json.dumps(draft.model_dump(mode="json"), ensure_ascii=False)
            else:
                user = json.loads(request.messages[-1].content)
                if not user.get("observations"):
                    draft = WorkerAnswerDraft(action="observe", summary="", payload_json="",
                                              observation_request="读取本地材料", reason="")
                else:
                    draft = WorkerAnswerDraft(action="answer", summary="材料核对完成",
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
        if task["status"] in ("completed", "failed", "stopped", "timeout", "interrupted"):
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
        fact = app.state.exploration.create_node(
            tid, NodeWrite(kind="fact", state="confirmed",
                           payload={"summary": "观察证据", "provenance": "observed",
                                    "confidence": "observed"}, origin="worker"))
        task = app.state.tasks.detail(tid)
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
        app.state.exploration.create_node(
            tid, NodeWrite(kind="fact", state="confirmed",
                           payload={"summary": "已观察证据", "provenance": "observed",
                                    "confidence": "observed"}, origin="worker"))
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
        repo.set_todos([TodoDraft(id="t1", text="继续核对", done=False)])
    # 新应用实例读取同一 PostgreSQL activity，Todo 不依赖进程内存。
    app2 = create_app(settings(database_dsn), engine_config=EngineConfig(workers=1))
    with TestClient(app2, base_url="http://localhost"):
        repo2 = ArtexRepository(db, app2.state.exploration.store, tid, task["exploration_id"], task["run_id"])
        todos = repo2.get_todos()
        assert todos == [{"id": "t1", "text": "继续核对", "done": False}]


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
                else:
                    draft = WorkerAnswerDraft(action="answer", summary="本地结论",
                                              payload_json='{"ok": true}', observation_request="", reason="")
                return _Reply(json.dumps(draft.model_dump(mode="json"), ensure_ascii=False),
                              "stop", TokenUsage(1, 1), p.config.model)
            p._send = send
            return p
        worker = WorkerAgent(
            repo, provider_factory=factory,
            evidence_verifier=lambda item, summary, payload, observations: {
                "accepted": payload == {"ok": True}, "provenance": "observed",
                "confidence": "observed"},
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
