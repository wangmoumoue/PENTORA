"""Helpers for parsing structured JSON from LLM replies."""

import json
import re

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json(text):
    if not isinstance(text, str):
        raise ValueError("LLM reply is not text")
    match = _FENCE.search(text)
    if match:
        text = match.group(1)
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise ValueError("LLM reply does not contain a JSON object")
