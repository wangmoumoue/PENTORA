"""ARTEX 风格 Planner/Worker + EngineRuntime 调度切片（真实 DB、Mock Provider）。"""

import asyncio
import json
from time import monotonic, sleep

from fastapi.testclient import TestClient

from pentora.agent.artex.models import (
    GoalProofDraft,
    IntentDraft,
    PlannerDraft,
    WaitDraft,
    WorkerAnswerDraft,
)
from pentora.agent.artex.planner import PlannerAgent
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
                        ], wait=WaitDraft(prerequisite_ids=[], reason=""), reason="prove")
                else:
                    draft = PlannerDraft(
                        decision="progress", done=True, intents=[
                            IntentDraft(summary="核对合成材料", priority=5, parent_ids=[], asset_ids=[])
                        ], proofs=[], wait=WaitDraft(prerequisite_ids=[], reason=""), reason="dispatch")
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
            evidence_verifier=lambda item, payload, observations: {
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
