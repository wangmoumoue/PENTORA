"""MCP tools exposed through the unified ToolExecutor."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ..collaboration.mcp import MCPService
from .base import ToolAdapter
from .runtime import current_runtime


class MCPListToolsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server_id: Annotated[int, Field(ge=1)]


class MCPToolView(BaseModel):
    name: str
    description: str = ""
    input_schema: dict = Field(default_factory=dict)


class MCPListToolsOutput(BaseModel):
    server_id: int
    tools: list[MCPToolView]


def mcp_list_tools(data: MCPListToolsInput):
    runtime = current_runtime()
    rows = MCPService(runtime.database).tools(data.server_id)
    return {
        "server_id": data.server_id,
        "tools": [
            {
                "name": row["name"],
                "description": row["description"] or "",
                "input_schema": row["input_schema"] or {},
            }
            for row in rows
        ],
    }


class MCPCallInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server_id: Annotated[int, Field(ge=1)]
    tool_name: Annotated[str, Field(min_length=1, max_length=200)]
    arguments: dict = Field(default_factory=dict)


class MCPCallOutput(BaseModel):
    server_id: int
    tool_name: str
    result: dict


def mcp_call(data: MCPCallInput):
    runtime = current_runtime()
    result = MCPService(runtime.database).call(
        data.server_id, data.tool_name, data.arguments,
    )
    return {"server_id": data.server_id, "tool_name": data.tool_name, "result": result}


MCP_TOOLS = {
    "mcp_list_tools": ToolAdapter(
        "列出已注册本地 MCP Server 的工具缓存。",
        MCPListToolsInput,
        MCPListToolsOutput,
        mcp_list_tools,
        category="offline",
    ),
    "mcp_call": ToolAdapter(
        "调用本地 MCP Server 的 tools/call，并将结果返回给 Agent。",
        MCPCallInput,
        MCPCallOutput,
        mcp_call,
        category="offline",
    ),
}
