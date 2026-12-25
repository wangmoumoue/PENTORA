"""ARTEX 默认可用的本地只读观察/验证组件（不接真实外部工具）。

已知限制：仅用于本地模拟流程，做字符串/数字 grounding 与 activity 绑定校验；
它不能做语义推理，无法可靠区分“问题里出现的词”和“已确认事实”，
也不能替代真实 tool_result / traffic / finding 证据。真实安全结论必须等真实工具证据链。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def local_observation_tool(request, item):
    """默认本地只读观察：返回当前 Intent 上下文，不触碰外部目标。"""
    return {
        "source": "local",
        "ok": True,
        "read_only": True,
        "request": str(request),
        "intent_id": item.intent_id,
        "summary": item.summary,
        "payload": item.payload,
    }


def _evidence_text(observations):
    parts = []
    for entry in observations:
        if not isinstance(entry, dict):
            continue
        observation = entry.get("observation")
        if isinstance(observation, dict):
            # 不把模型自己提出的 request 算作证据，避免自证。
            parts.append(json.dumps({k: v for k, v in observation.items() if k != "request"},
                                    ensure_ascii=False, sort_keys=True, default=str))
    return "\n".join(parts).lower()


def _grounded(value, evidence, strict_text=True):
    if isinstance(value, dict):
        return all(_grounded(v, evidence, strict_text) for v in value.values())
    if isinstance(value, (list, tuple)):
        return all(_grounded(v, evidence, strict_text) for v in value)
    if isinstance(value, bool):
        return str(value).lower() in evidence
    if isinstance(value, (int, float)):
        return str(value) in evidence
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return True
        numbers = _NUMBER.findall(text)
        if numbers and any(n not in evidence for n in numbers):
            return False
        if strict_text and len(text) >= 2 and text not in evidence:
            return False
        return True
    return False


def local_evidence_verifier(item, summary, payload, observations):
    """默认证据验证：成功观察 + payload/summary 中数字与文本必须能在观察内容中找到。"""
    observed_ok = any(
        isinstance(o, dict) and isinstance(o.get("observation"), dict)
        and o["observation"].get("ok") is True and o["observation"].get("source") == "local"
        for o in observations)
    evidence = _evidence_text(observations)
    summary_text = str(summary).strip()
    grounded_summary = bool(summary_text) and _grounded(summary_text, evidence, strict_text=True)
    grounded_payload = isinstance(payload, dict) and _grounded(payload, evidence)
    accepted = bool(observed_ok and grounded_summary and grounded_payload
                    and payload.get("ok") is True)
    activity_id = None
    if accepted:
        for entry in reversed(observations):
            if (isinstance(entry, dict) and type(entry.get("activity_id")) is int
                    and isinstance(entry.get("observation"), dict)
                    and entry["observation"].get("source") == "local"):
                activity_id = entry["activity_id"]
                break
    return {"accepted": accepted,
            "provenance": "observed" if accepted else "model",
            "confidence": "observed" if accepted else "unverified",
            "provenance_activity_id": activity_id}


def default_transcript_store():
    from pentora.agent.core.transcript import TranscriptStore
    explicit = os.environ.get("PENTORA_AGENT_TRANSCRIPT_DIR")
    root = (Path(explicit) if explicit
            else Path(tempfile.gettempdir()) / f"pentora-artex-transcripts-{os.getpid()}")
    try:
        return TranscriptStore(root)
    except Exception:
        return None
