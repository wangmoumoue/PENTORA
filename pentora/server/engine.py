"""将任务执行器协议与引擎装配在一起，生产启动不导入测试替身。"""

from dataclasses import replace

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

    def notify(self, kind="recheck", detail=""):
        return self._invoke(self.engine.notify_agent, kind, detail)

    def cancel_work(self, intent_id, reason="worker_killed"):
        return self._invoke(self.engine.cancel_work, intent_id, reason)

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
            if getattr(self.agents, "artex", False):
                self.summary = {"source": "artex", "completed": result.completed,
                                "records": result.records, "error": result.error}
            else:
                self.summary = {"source": "mock", "completed": result.completed,
                                "records": result.records, "error": result.error}
                goals = self.agents.goals
                if getattr(goals, "agent_kind", None) == "formal":
                    planner = self.agents.planner.planner
                    worker = self.agents.worker
                    self.summary.update(
                        goals_source=goals.source, planner_source=planner.source,
                        worker_source=getattr(worker, "source", "mock"),
                        planner_rounds=planner.rounds,
                    )
                    if any(self.summary.get(k) == "openai"
                           for k in ("goals_source", "planner_source", "worker_source")):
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
        if agents is not None and getattr(agents, "artex", False):
            agents = replace(agents, runtime_config=runtime_config)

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

def artex_workflow_factory(*, provider_factory, include_goals=True, observation_tool=None,
                           evidence_verifier=None, transcript_store=None, tool_registry=None):
    """构建 ARTEX 风格组件；provider 配置显式提供，Worker 默认具备本地只读工具与验证器。"""
    from pentora.agent.artex.defaults import (
        default_transcript_store, local_evidence_verifier, local_observation_tool)

    def build(**runtime):
        from pentora.agent.artex import ArtexRepository, GoalsAgent, PlannerAgent, WorkerAgent
        from pentora.engine import Components
        database = runtime["tasks"].repo.exploration.db
        repo = ArtexRepository(database, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        goals = GoalsAgent(repo, provider_factory=provider_factory) if include_goals else None
        return Components(
            goals=goals,
            planner=PlannerAgent(repo, provider_factory=provider_factory),
            worker=WorkerAgent(
                repo, provider_factory=provider_factory,
                evidence_verifier=evidence_verifier or local_evidence_verifier,
                observation_tool=observation_tool or local_observation_tool,
                transcript_store=(transcript_store if transcript_store is not None
                                  else default_transcript_store()),
                tool_registry=tool_registry),
            artex=True)
    return build

def default_artex_factory():
    """默认 ARTEX factory：需显式 agent_mode=artex 且任务配置 openai LLM Profile。"""
    def build(**runtime):
        from pentora.agent.artex import ArtexRepository, GoalsAgent, PlannerAgent, WorkerAgent
        from pentora.engine import Components
        from pentora.llm import OpenAIProvider, ProviderConfig
        database = runtime["tasks"].repo.exploration.db
        profile_id = runtime["config"].llm_profile_id
        from pentora.agent.artex.goals import GoalProviderUnavailable
        def provider_factory(_profile, request_id):
            if profile_id is None:
                raise GoalProviderUnavailable("no LLM profile configured")
            with database.connect() as conn:
                row = conn.execute(
                    "SELECT id,format,model,base_url,api_key FROM llm_profiles WHERE id=%s",
                    (profile_id,),
                ).fetchone()
            if row is None or row["format"] != "openai":
                raise GoalProviderUnavailable("no available ARTEX provider")
            return OpenAIProvider(ProviderConfig(row["model"], profile_id=row["id"]),
                                  api_key=row["api_key"] or "", base_url=row["base_url"] or "")
        from pentora.agent.artex.defaults import (
            default_transcript_store, local_evidence_verifier, local_observation_tool)
        repo = ArtexRepository(database, runtime["graph"].store, runtime["task_id"],
                               runtime["exploration_id"], runtime["run_id"])
        return Components(
            goals=GoalsAgent(repo, provider_factory=provider_factory),
            planner=PlannerAgent(repo, provider_factory=provider_factory),
            worker=WorkerAgent(
                repo, provider_factory=provider_factory,
                evidence_verifier=local_evidence_verifier,
                observation_tool=local_observation_tool,
                transcript_store=default_transcript_store()),
            artex=True)
    return build
