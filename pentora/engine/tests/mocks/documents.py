"""显式注入的本地文档夹具。网址仅作快照标签，不发送请求。"""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from threading import Event

from pentora.engine import CheckResult, Components
from pentora.findings.models import EvidenceWrite, FindingEvidenceWrite, FindingWrite
from pentora.graphs.asset.models import AssetWrite
from pentora.graphs.exploration.models import EdgeWrite, NodePatch, NodeWrite
from pentora.tasks.lifecycle import Conflict, UnauthorizedScope
from . import MockGoalsAgent, MockPlannerAgent, MockWorkerAgent

HOST = "docs.example.org"
DOCUMENTS = (("sample-a", "title=示例甲"), ("sample-b", "title="))


@dataclass(frozen=True)
class Document:
    name: str
    content: str
    goal_id: int


@dataclass(frozen=True)
class GoalRef:
    task_id: int
    run_id: int
    exploration_id: int
    node_id: int
    text: str


def document_scenario(task_id, run_id, graph, assets, tasks, findings, *, wait=False, block=False,
                      third=False, checkpoint=None):
    """每次运行独立构造。装配时不读写任务，也不启动工作。"""
    trace = dict(source="mock", task_id=task_id, run_id=run_id)
    samples = DOCUMENTS + (("sample-c", "title=示例丙"),) if third else DOCUMENTS
    work = MappingProxyType({})
    cancelled = Event()

    async def persist(write, *args):
        # 取消协程不会中止同步数据库线程，提交前再检查一次。
        try:
            return await asyncio.to_thread(write, *args)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    @contextmanager
    def transaction():
        with tasks.run_transaction(task_id, run_id) as (conn, config):
            if ("subdomain", HOST) not in config.scope:
                raise UnauthorizedScope("synthetic document scope required")
            yield conn
            if cancelled.is_set():
                raise RuntimeError("cancelled document batch")

    def node(conn, kind, state, payload, anchors=()):
        body = NodeWrite(kind=kind, state=state, origin="mock", payload={**trace, **payload},
                         anchor_asset_ids=list(anchors))
        return graph.create_node(task_id, body, conn=conn)["id"]

    def edge(conn, src, dst, rel):
        graph.add_edge(task_id, EdgeWrite(src_id=src, dst_id=dst, rel=rel), conn=conn)

    class Goals(MockGoalsAgent):
        _started = False
        _ref = None

        @property
        def reference(self):
            if self._ref is None:
                raise Conflict("goal not committed")
            return self._ref

        @property
        def goal_id(self):
            return self.reference.node_id

        def save(self, text):
            with transaction() as conn:
                row = graph.create_node(task_id, NodeWrite(
                    kind="goal", state="open", origin="mock", payload=dict(trace, text=text),
                ), conn=conn)
                return GoalRef(task_id, run_id, row["exploration_id"], row["id"], text)

        async def goals(self):
            if self._ref is not None:
                return (self._ref.text,)
            if self._started:
                raise Conflict("initialization already attempted")
            self._started = True
            texts = await super().goals()
            if len(texts) != 1 or not texts[0].strip():
                raise ValueError("one synthetic goal required")
            self._ref = await persist(self.save, texts[0].strip())
            return (self._ref.text,)

    goals_agent = Goals()

    class Planner(MockPlannerAgent):
        _started = False

        @property
        def published(self):
            return work

        def save(self, goal):
            batch = {}
            with transaction() as conn:
                for name, content in samples:
                    data = dict(document=name, goal_id=goal.node_id)
                    intent = node(conn, "intent", "open", data)
                    edge(conn, goal.node_id, intent, "spawns")
                    batch[intent] = Document(name, content, goal.node_id)
            return MappingProxyType(batch)

        async def plan(self, event, goals):
            nonlocal work
            goal = goals_agent.reference
            if type(event.run_id) is not int or event.run_id != run_id or goals != (goal.text,):
                raise Conflict("wrong run or goal")
            if self._started or event.kind != ("wake" if self.events else "start"):
                raise Conflict("unexpected planning event")
            if await super().plan(event, goals) is None:
                return None
            self._started = True
            work = await persist(self.save, goal)
            return tuple(work)

    def candidate(conn, intent, fact, asset, name, content):
        finding = findings.create(task_id, FindingWrite(
            vulnclass="mock-document", name="【合成文档】标题为空，待复核",
            severity="", summary="仅用于本地联调，无安全结论", asset_ids=[asset],
            trigger=f"mock:{run_id}:{intent}:{name}",
        ), synthetic=True, conn=conn)
        edge(conn, finding["node_id"], fact, "derived_from")
        request, response = name.encode(), content.encode()
        snapshot = findings.import_evidence(task_id, EvidenceWrite(
            source_traffic_id=f"mock:{run_id}:{intent}:{name}", captured_at=1700000000,
            url=f"https://{HOST}/mock/{name}", method="GET", status=200, content_type="text/plain",
            req_hash=sha256(request).hexdigest(), resp_hash=sha256(response).hexdigest(),
            req_len=len(request), resp_len=len(response),
        ), conn=conn)
        binding = findings.bind_evidence(task_id, finding["id"], FindingEvidenceWrite(
            snapshot_id=snapshot["id"], role="synthetic", note="合成样本，无真实流量",
        ), conn=conn)
        return dict(finding_id=finding["id"], snapshot_id=snapshot["id"], binding_id=binding["id"])

    class Worker(MockWorkerAgent):
        def save(self, intent):
            sample = work[intent]
            data = dict(document=sample.name, goal_id=sample.goal_id)
            content = sample.content
            present = bool(content.removeprefix("title=").strip())
            with transaction() as conn:
                graph.update_node(task_id, intent, NodePatch(state="running"), conn=conn)
                asset = assets.ingest(AssetWrite(type="subdomain", domain=HOST,
                                      description="mock 合成文档归属"), task_id=task_id, conn=conn)["id"]
                fact = node(conn, "fact", "confirmed", dict(
                    **data, intent_id=intent, title_present=present, summary="合成文档标题字段核对",
                ), [asset])
                edge(conn, intent, fact, "yields")
                result = dict(**trace, **data, fact_id=fact, asset_id=asset)
                if not present:
                    result.update(candidate(conn, intent, fact, asset, data["document"], content))
                graph.update_node(task_id, intent, NodePatch(state="done", payload=result), conn=conn)
            return CheckResult(intent, 1)

        async def process(self, work_id):
            if type(work_id) is not int or work_id not in work:
                raise Conflict("unpublished document")
            # 两个同步点均在事务外，允许独立观察准入、提交和回执。
            if checkpoint:
                await checkpoint("entered", work_id, work[work_id])
            result = await persist(self.save, work_id)
            if checkpoint:
                await checkpoint("committed", work_id, work[work_id])
            return result

    return Components(goals_agent, Planner(wait=wait), Worker(block=block))
