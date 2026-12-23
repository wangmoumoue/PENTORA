"""将任务执行器协议与引擎装配在一起，生产启动不导入测试替身。"""

from pentora.engine import ControlUnknown, Engine
from pentora.graphs.asset.service import AssetService
from pentora.tasks.manager import TaskManager
from pentora.tasks.models import TaskStatus
from pentora.tasks.runtime import TaskRuntime


class EngineControl:
    def __init__(self, engine, task_id, run_id, agents, authorize):
        self.engine = engine
        self.task_id = task_id
        self.run_id = run_id
        self.agents = agents
        self.authorize = authorize
        self.summary = None
        self.result = None
        self.stop_pending = False

    def start(self):
        # 等待任务事务提交后由 sync_budget 放行，不提前执行工作。
        return self.engine.start(self.task_id, self.run_id, self.agents, deferred=True, authorize=self.authorize)

    def _invoke(self, operation, *args, **kwargs):
        try:
            return operation(self.run_id, *args, **kwargs)
        except ControlUnknown as exc:
            # 保持 TaskManager 的 operation 句柄，实际回调结束后按持久状态复核。
            exc.future.result()
            raise

    def freeze(self):
        self.stop_pending = self._invoke(self.engine.freeze)

    def pause(self):
        self._invoke(self.engine.pause)

    def resume(self):
        self._invoke(self.engine.resume, deferred=True)

    def sync_budget(self, budget, sampled_at=None):
        self._invoke(self.engine.activate, budget, sampled_at)

    def stop(self):
        try:
            self.engine.stop(self.run_id)
        except TimeoutError:
            self.stop_pending = True
            raise

    def status(self):
        # 删除先关闭执行器，若删除事务回滚，仍需用原结果重试结算。
        if self.result is not None:
            return TaskStatus(self.result.state)
        snapshot = self.engine.get_status(self.run_id)
        if snapshot["alive"]:
            if snapshot["state"] in ("running", "paused"):
                return TaskStatus(snapshot["state"])
            raise RuntimeError("engine transition pending")
        result = self.engine.wait(self.run_id)
        self.result = result
        if result.simulated:
            # 在任务结算事务内附加真实计数，不写人工 note 或原始文档。
            self.summary = {"source": "mock", "completed": result.completed,
                            "records": result.records, "error": result.error}
            from pentora.agent.goals import GoalsAgent
            goals = self.agents.goals
            if isinstance(goals, GoalsAgent):
                self.summary.update(goals_source=goals.source, downstream_source="mock",
                                    goals_error=goals.error, goals_phase=goals.phase)
                if self.agents.multi_round:
                    planner = self.agents.planner.planner
                    self.summary.update(planner_source=planner.source, worker_source="mock",
                                        planner_rounds=planner.rounds, planner_error=planner.error,
                                        downstream_source="mixed" if planner.source != "mock" else "mock")
                    if self.agents.document_checkpoints:
                        model = self.agents.worker.source
                        self.summary.update(worker_model_source=model, record_source="mock", tool_source="mock")
                        if model != "mock":
                            self.summary.update(source="mixed", downstream_source="mixed")
                if goals.source != "mock" or self.summary.get("planner_source", "mock") != "mock":
                    self.summary["source"] = "mixed"
        return TaskStatus(result.state)

    def close(self):
        rt = self.engine.active_runtime
        if rt and rt.run_id == self.run_id:
            self.engine.stop(self.run_id)
            self.engine.release(self.run_id)


def assemble_engine(database, exploration, repository, config=None, agent_factory=None, *,
                    goals_factory=None, tasks=None):
    engine = Engine(exploration, AssetService(database), config)

    def runtime_factory(task_id, exploration_id, run_id, runtime_config):
        agents = None
        if goals_factory:
            agents = goals_factory(task_id=task_id, run_id=run_id, exploration_id=exploration_id,
                                    config=runtime_config, tasks=tasks(), graph=exploration,
                                    assets=engine.asset_service)
        elif agent_factory:
            agents = agent_factory(task_id, run_id, engine.exploration_service, engine.asset_service)

        def authorize():
            # 工作准入复用任务仓储，用独立短连接核对本批次的授权与约束。
            with repository.read_connection() as conn:
                task = repository.get(conn, task_id)
                return (task.run_id == run_id and task.status == TaskStatus.RUNNING
                        and task.exploration_id == exploration_id
                        and set(runtime_config.scope) <= set(repository.approved(conn, task_id))
                        and runtime_config.constraints == tuple(
                            (c["kind"], c["text"]) for c in repository.constraints(conn, exploration_id)))

        control = EngineControl(engine, task_id, run_id, agents, authorize)
        return TaskRuntime(task_id, exploration_id, run_id, runtime_config, control,
                           max_workers=engine.config.workers)

    return engine, TaskManager(runtime_factory)


class _VerifiedPlanner:
    """首次交接和每次唤醒都重新核实节点编号、状态、内容和边。"""

    def __init__(self, goals, planner):
        self.goals, self.planner = goals, planner

    async def plan(self, event, goals):
        if event.run_id != self.goals.run_id or await self.goals.goals() != goals:
            raise RuntimeError("stale goal references")
        return await self.planner.plan(event, goals)


def document_goals_factory(case, *, source, provider_factory, downstream, mock_document=None):
    """显式注入已审核合成输入和固定下游组件，不加载任何默认模型或测试夹具。"""
    from pentora.agent.goals import GoalsAgent
    from pentora.engine import Components

    def build(**runtime):
        goals = GoalsAgent(**runtime, case=case, source=source, provider_factory=provider_factory,
                           mock_document=mock_document)
        planner, worker = downstream(goals)
        return Components(goals, _VerifiedPlanner(goals, planner), worker)
    return build


def approved_openai_provider(*, endpoint, model, key_file):
    """只允许显式批准的模型及地址，数据库不提供凭据或可自由切换的目的地。"""
    from pathlib import Path

    from pentora.agent.goals import GoalError
    from pentora.llm import OpenAIProvider, ProviderConfig

    def create(profile, request_id):
        if (not profile or profile["format"] != "openai" or profile["model"] != model
                or not endpoint or profile["base_url"] != endpoint):
            raise GoalError("model_configuration")
        try:
            key = Path(key_file).read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            raise GoalError("model_configuration") from None
        return OpenAIProvider(ProviderConfig(model, profile_id=profile["id"]), base_url=endpoint, api_key=key)
    return create


def document_planner_factory(case, catalog, *, goals_source, goals_provider, planner_source, planner_provider,
                             worker_provider=None, worker_source="mock", document_views=None):
    """仅显式装配预审样本，不读取默认密钥，不加载测试模块。"""
    from pentora.agent.goals import GoalsAgent
    from pentora.agent.planner import MockDocumentWorker, PlannerAgent
    from pentora.engine import Components

    if worker_provider is not None:
        from dataclasses import replace
        from pentora.agent.core.document_views import Directory
        if document_views is not None and catalog.tools is not None and document_views != catalog.tools:
            raise ValueError("conflicting document directories")
        tools = document_views if document_views is not None else catalog.tools
        catalog = replace(catalog, tools=Directory() if tools is None else tools)
    if (catalog.version == "document-v2") != (worker_provider is not None):
        raise ValueError("document worker and catalog mismatch")

    def build(**runtime):
        goals = GoalsAgent(**runtime, case=case, source=goals_source, provider_factory=goals_provider)
        planner = PlannerAgent(goals, catalog, source=planner_source, provider_factory=planner_provider)
        if worker_provider is not None:
            from pentora.agent.worker import WorkerAgent
            from pentora.findings.service import FindingService
            worker = WorkerAgent(goals, catalog, FindingService(goals.graph.db, goals.graph),
                                 worker_source, worker_provider,
                                 catalog.tools)
            return Components(goals, _VerifiedPlanner(goals, planner), worker,
                              multi_round=True, document_checkpoints=True)
        return Components(goals, _VerifiedPlanner(goals, planner), MockDocumentWorker(goals, catalog),
                          multi_round=True)
    return build
