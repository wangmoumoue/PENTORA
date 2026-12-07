"""OpenAI-style tool schemas for the multi-turn WorkerAgent."""

from ...tools.registry import TOOLS


def build_tool_schemas(keys=None):
    schemas = []
    selected = set(keys) if keys is not None else None
    for key, adapter in TOOLS.items():
        if selected is not None and key not in selected:
            continue
        parameters = adapter.input_model.model_json_schema()
        parameters.pop("title", None)
        schemas.append({
            "type": "function",
            "function": {
                "name": key,
                "description": adapter.description,
                "parameters": parameters,
            },
        })
    return schemas
