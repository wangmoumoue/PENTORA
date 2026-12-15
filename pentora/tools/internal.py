"""Internal graph tools available to agents.

These tools let an agent query and write the two graphs through the same
ToolExecutor boundary as external collectors. They never touch files or the
network directly.
"""

from typing import Annotated, Literal

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from ..graphs.asset.models import AssetWrite
from ..graphs.asset.store import AssetStore
from .base import ToolAdapter, ToolExecutionError
from .runtime import current_runtime

AssetKind = Literal["root_domain", "subdomain", "ip", "cidr", "url"]


class ListAssetsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: AssetKind | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 50


class AssetView(BaseModel):
    id: int
    type: str
    identifier: str | None = None
    description: str = ""


class ListAssetsOutput(BaseModel):
    assets: list[AssetView]


def list_assets(data: ListAssetsInput):
    runtime = current_runtime()
    with runtime.database.connect() as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.type, COALESCE(a.url, a.domain, a.ip, a.c_segment::text) AS identifier, a.description
            FROM task_asset_links l
            JOIN assets a ON a.id = l.asset_id
            WHERE l.task_id = %s AND (%s::text IS NULL OR a.type = %s)
            ORDER BY a.id LIMIT %s
            """, (runtime.task_id, data.kind, data.kind, data.limit),
        ).fetchall()
    return {"assets": [dict(row) for row in rows]}


class InsertAsset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: AssetKind
    identifier: Annotated[str, Field(min_length=1, max_length=1000)]
    description: str = ""


class InsertAssetsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assets: Annotated[list[InsertAsset], Field(min_length=1, max_length=100)]


class InsertAssetsOutput(BaseModel):
    asset_ids: list[int]


def insert_assets(data: InsertAssetsInput):
    runtime = current_runtime()
    ids = []
    with runtime.database.connect() as conn:
        for item in data.assets:
            try:
                body = AssetWrite(
                    type=item.type, identifier=item.identifier,
                    description=item.description or "Agent-inserted asset",
                )
                row = AssetStore.ingest(
                    conn, body, task_company_id=runtime.company_id, task_id=runtime.task_id,
                )
                AssetStore.link_task(
                    conn, runtime.task_id, row["id"], source="discovery",
                    summary="Agent-inserted asset",
                )
                ids.append(row["id"])
            except ValueError as exc:
                raise ToolExecutionError(f"invalid asset {item.identifier}: {exc}") from exc
    return {"asset_ids": ids}


class ListFactsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: Annotated[int, Field(ge=1, le=100)] = 50


class FactView(BaseModel):
    id: int
    state: str
    summary: str = ""
    detail: str = ""


class ListFactsOutput(BaseModel):
    facts: list[FactView]


def list_facts(data: ListFactsInput):
    runtime = current_runtime()
    with runtime.database.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, state, payload FROM exploration_nodes
            WHERE exploration_id = %s AND kind = 'fact'
            ORDER BY id DESC LIMIT %s
            """, (runtime.exploration_id, data.limit),
        ).fetchall()
    facts = [
        {
            "id": row["id"],
            "state": row["state"],
            "summary": (row["payload"] or {}).get("summary", ""),
            "detail": (row["payload"] or {}).get("detail", ""),
        }
        for row in rows
    ]
    return {"facts": facts}


class RecordFactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: Annotated[str, Field(min_length=1, max_length=500)]
    detail: Annotated[str, Field(max_length=4000)] = ""
    asset_ids: Annotated[list[int], Field(max_length=100)] = Field(default_factory=list)
    payload: dict = Field(default_factory=dict)


class RecordFactOutput(BaseModel):
    fact_node_id: int


def record_fact(data: RecordFactInput):
    runtime = current_runtime()
    with runtime.database.connect() as conn:
        fact = conn.execute(
            """
            INSERT INTO exploration_nodes (
                exploration_id, kind, state, origin, payload, completed_at
            ) VALUES (%s, 'fact', 'confirmed', 'tool', %s, now())
            RETURNING *
            """, (
                runtime.exploration_id,
                Jsonb({"summary": data.summary, "detail": data.detail, **data.payload}),
            ),
        ).fetchone()
        if runtime.intent_id is not None:
            conn.execute(
                """
                INSERT INTO exploration_edges (exploration_id, src_id, rel, dst_id)
                VALUES (%s, %s, 'yields', %s) ON CONFLICT DO NOTHING
                """, (runtime.exploration_id, runtime.intent_id, fact["id"]),
            )
        for asset_id in dict.fromkeys(data.asset_ids):
            conn.execute(
                "INSERT INTO exploration_anchors (node_id, asset_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (fact["id"], asset_id),
            )
            AssetStore.link_task(
                conn, runtime.task_id, asset_id, source="discovery",
                summary=data.summary, source_node_id=fact["id"],
            )
        conn.execute(
            """
            INSERT INTO activity (exploration_id, node_id, kind, summary, detail, metadata)
            VALUES (%s, %s, 'agent_fact', %s, %s, %s)
            """, (
                runtime.exploration_id, fact["id"], data.summary, data.detail,
                Jsonb({"fact_node_id": fact["id"], "actor": runtime.actor}),
            ),
        )
    return {"fact_node_id": fact["id"]}


INTERNAL_TOOLS = {
    "list_assets": ToolAdapter(
        "列出当前任务关联的资产，供 Agent 共享上下文。",
        ListAssetsInput,
        ListAssetsOutput,
        list_assets,
        category="offline",
    ),
    "insert_assets": ToolAdapter(
        "将 Agent 观察到的域名/IP/CIDR/URL 写入 Asset Graph。",
        InsertAssetsInput,
        InsertAssetsOutput,
        insert_assets,
        category="offline",
    ),
    "list_facts": ToolAdapter(
        "列出当前探索图最近的 Fact，供 Worker 共享观察。",
        ListFactsInput,
        ListFactsOutput,
        list_facts,
        category="offline",
    ),
    "record_fact": ToolAdapter(
        "向当前探索图写入一条结构化 Fact 和资产锚点。",
        RecordFactInput,
        RecordFactOutput,
        record_fact,
        category="offline",
    ),
}
