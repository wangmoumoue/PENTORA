"""Task snapshot consumed by planner and worker."""

from dataclasses import dataclass, field

from ..governance.access import load_scope_rules


@dataclass
class TaskContext:
    task_id: int
    exploration_id: int
    name: str
    goal: str
    description: str
    status: str
    company_id: int | None
    round_no: int
    plan_quiet_mode: bool = True
    goals: list[dict] = field(default_factory=list)
    facts: list[dict] = field(default_factory=list)
    intents: list[dict] = field(default_factory=list)
    assets: list[dict] = field(default_factory=list)
    scope_rules: list[dict] = field(default_factory=list)
    constraints: list[dict] = field(default_factory=list)
    skills: list[dict] = field(default_factory=list)
    anchors: dict[int, set[int]] = field(default_factory=dict)

    @property
    def origin_fact_id(self):
        for node in self.facts:
            if node["state"] == "origin":
                return node["id"]
        return None

    @property
    def open_goal(self):
        for node in self.goals:
            if node["state"] == "open":
                return node
        return None

    @property
    def open_intents(self):
        return [node for node in self.intents if node["state"] == "open"]

    @property
    def active_intents(self):
        return [node for node in self.intents if node["state"] in ("open", "running", "paused")]

    @property
    def covered_asset_ids(self):
        covered = set()
        for fact in self.facts:
            covered.update(self.anchors.get(fact["id"], set()))
        return covered

    def intent_assets(self, intent):
        return self.anchors.get(intent["id"], set())

    def assets_by_type(self):
        grouped = {}
        for asset in self.assets:
            grouped.setdefault(asset["type"], []).append(asset)
        return grouped


def load_task_context(database, task_id):
    with database.connect() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = %s", (task_id,)).fetchone()
        if task is None:
            raise LookupError(f"task {task_id} not found")
        exploration = conn.execute(
            "SELECT * FROM explorations WHERE id = %s", (task["exploration_id"],),
        ).fetchone()
        nodes = conn.execute(
            "SELECT * FROM exploration_nodes WHERE exploration_id = %s ORDER BY id",
            (exploration["id"],),
        ).fetchall()
        assets = conn.execute(
            """
            SELECT a.* FROM task_asset_links l
            JOIN asset_api_records a ON a.id = l.asset_id
            WHERE l.task_id = %s ORDER BY a.id
            """, (task_id,),
        ).fetchall()
        anchor_rows = conn.execute(
            """
            SELECT a.node_id, a.asset_id FROM exploration_anchors a
            JOIN exploration_nodes n ON n.id = a.node_id
            WHERE n.exploration_id = %s
            """, (exploration["id"],),
        ).fetchall()
        constraints = conn.execute(
            "SELECT * FROM task_constraints WHERE exploration_id = %s ORDER BY id",
            (exploration["id"],),
        ).fetchall()
        scope_rules = load_scope_rules(conn, task_id)
        skills = conn.execute(
            "SELECT key, name, description, content FROM skills WHERE enabled ORDER BY key",
        ).fetchall()

    anchors = {}
    for row in anchor_rows:
        anchors.setdefault(row["node_id"], set()).add(row["asset_id"])
    goals = [node for node in nodes if node["kind"] == "goal"]
    facts = [node for node in nodes if node["kind"] == "fact"]
    intents = [node for node in nodes if node["kind"] == "intent"]
    return TaskContext(
        task_id=task_id,
        exploration_id=exploration["id"],
        name=task["name"],
        goal=task["goal"],
        description=task["description"],
        status=task["status"],
        company_id=task["company_id"],
        round_no=exploration["round_no"],
        plan_quiet_mode=bool(task["plan_quiet_mode"]),
        goals=goals,
        facts=facts,
        intents=intents,
        assets=assets,
        scope_rules=scope_rules,
        constraints=constraints,
        skills=skills,
        anchors=anchors,
    )
