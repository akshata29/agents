"""Names and partition contracts for the existing accelerator state containers."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Container:
    name: str
    partition_key: str
    default_ttl_seconds: int | None


FINAGENT_SESSIONS = Container("finagent_sessions", "/session_id", 7_776_000)
DEEP_RESEARCH_SESSIONS = Container("deep_research_sessions", "/session_id", 7_776_000)
ADVISOR_SESSIONS = Container("advisor_sessions", "/session_id", 7_776_000)
M365_STATE = Container("m365_state", "/id", 2_592_000)
MAF_CHECKPOINTS = Container("maf_checkpoints", "/workflow_run_id", 2_592_000)
HITL_APPROVAL_AUDIT = Container("hitl_approval_audit", "/workflow_run_id", None)
IQ_RETRIEVAL_AUDIT = Container("iq_retrieval_audit", "/session_id", 7_776_000)

CONTAINERS = {
    item.name: item
    for item in (
        FINAGENT_SESSIONS,
        DEEP_RESEARCH_SESSIONS,
        ADVISOR_SESSIONS,
        M365_STATE,
        MAF_CHECKPOINTS,
        HITL_APPROVAL_AUDIT,
        IQ_RETRIEVAL_AUDIT,
    )
}
