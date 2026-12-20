"""Bounded ACP delegation signals, not an agent or process inventory."""
from collections import Counter
from typing import Any


def capabilities(init: dict[str, Any]) -> dict[str, bool | None]:
    caps = init.get("agentCapabilities")
    if not isinstance(caps, dict):
        caps = {}
    return {
        key: caps[key] if type(caps.get(key)) is bool else None
        for key in ("delegateToolsSupport", "mainAgentSupport", "multitaskSupport")
    }


def delegation(run: Any) -> dict[str, Any]:
    """Report only recognized explicit ACP tool names, never titles or inputs."""
    names: Counter[str] = Counter()
    states: Counter[str] = Counter()
    for key, tool in run.tool_calls.items():
        detail = run.tool_details.get(key, {})
        explicit = [v for v in (detail.get("_metaToolName"), detail.get("name"),
                                 tool.get("name")) if v is not None]
        if not explicit or any(v != explicit[0] for v in explicit):
            continue
        name = explicit[0]
        if name not in ("Task", "Agent", "TeamCreate", "TeamDelete", "SendMessage"):
            continue
        status = tool.get("status")
        if status not in ("pending", "in_progress", "completed", "failed", "cancelled"):
            status = "unknown"
        names[name] += 1
        states[status] += 1
    return {
        "run_id": run.run_id,
        "scope": "retained_acp_tool_calls",
        "observed_calls": sum(names.values()),
        "by_tool": dict(names),
        "by_status": dict(states),
        "window_truncated": run.tool_calls_seen > len(run.tool_calls),
        "agent_count": None,
    }
