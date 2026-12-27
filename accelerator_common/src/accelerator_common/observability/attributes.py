"""Attribute registry: the single source for the telemetry catalog (observability plan section 2).

Every attribute the accelerators emit is registered here with a *class* and a *cardinality
budget*:

* ``R`` resource attribute (fixed per process)
* ``M`` bounded, permitted as a metric dimension
* ``S`` span / log only (unbounded allowed, never a metric dimension)
* ``X`` never emitted

Unknown enum values are coerced to ``"other"`` (:func:`coerce_enum`), never the raw string. A new
attribute must be added here, with its class, budget and PII verdict, in the same change that
emits it; ``redaction.py`` drops anything not registered (strict allow-list).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional

# --------------------------------------------------------------------------------------
# Enumerations (bounded values)
# --------------------------------------------------------------------------------------

APP_VALUES = frozenset(
    {"finagent", "deep_research", "advisor", "patterns", "mcp_yahoo", "m365_host", "hosted", "eval"}
)
RUN_KIND_VALUES = frozenset({"production", "evaluation", "redteam", "optimization"})  # seam S-14, cardinality 4
MODEL_ROLE_VALUES = frozenset({"planner", "specialist", "synthesizer", "fast", "router"})
WORKFLOW_OUTCOME_VALUES = frozenset({"completed", "failed", "cancelled", "paused_hitl", "timeout"})
TOOL_OUTCOME_VALUES = frozenset({"ok", "error", "approval_rejected", "denied"})
TOOL_APPROVAL_MODE_VALUES = frozenset({"always_require", "never_require"})
TOOL_TYPE_VALUES = frozenset({"function", "extension", "datastore"})
IQ_KIND_VALUES = frozenset({"foundry_iq", "web_iq", "work_iq", "fabric_iq"})
IQ_BACKEND_VALUES = frozenset(
    {"azure_search_kb", "web_iq_rest", "tavily", "local_markdown", "work_iq_mcp", "fabric_data_agent"}
)
IQ_FALLBACK_REASON_VALUES = frozenset(
    {"flag_off", "acl_missing", "timeout", "throttled", "unavailable", "error", "empty"}
)
IQ_ACL_MODE_VALUES = frozenset({"user_token", "app_only", "denied_fail_closed"})
IQ_OUTCOME_VALUES = frozenset({"ok", "fallback", "empty", "denied_acl", "error"})
IQ_QUERY_LENGTH_BUCKETS = frozenset({"<64", "<256", "<1024", ">=1024"})
HITL_PHASE_VALUES = frozenset({"requested", "decided"})
HITL_KIND_VALUES = frozenset({"plan_approval", "step_approval", "tool_approval", "recommendation_release"})
HITL_DECISION_VALUES = frozenset({"approved", "rejected", "modified", "timeout", "abandoned"})
HITL_BINDING_VALUES = frozenset({"ok", "mismatch"})
MCP_METHOD_VALUES = frozenset({"initialize", "tools/list", "tools/call", "ping", "notifications", "other"})
MCP_SERVER_ALIAS_VALUES = frozenset({"yahoo_finance", "ms_learn", "work_iq", "other"})
MCP_AUTH_VALUES = frozenset({"entra_jwt", "apim_mi", "none_dev"})
MCP_OUTCOME_VALUES = frozenset({"ok", "error", "unauthorized", "timeout"})
WS_ENDPOINT_VALUES = frozenset({"agent_ws", "progress_ws", "audio_ws", "approval_ws", "pubsub_ws", "other"})
SPEECH_LOCALE_VALUES = frozenset({"en-US", "en-GB", "es-ES", "fr-FR", "de-DE", "other"})
INSIGHT_KIND_VALUES = frozenset({"sentiment", "pii", "summary", "recommendation_draft"})
ADVISOR_OUTCOME_VALUES = frozenset({"ok", "error", "timeout"})
HOSTED_PROTOCOL_VALUES = frozenset({"responses", "invocations"})
OPERATION_VALUES = frozenset({"invoke_agent", "invoke_workflow", "execute_tool", "chat"})
REDACTION_RULE_VALUES = frozenset(
    {
        "denylist",
        "unregistered",
        "ssn",
        "jwt",
        "bearer",
        "sas",
        "secret",
        "filename",
        "url_query",
        "email",
        "card",
        "user_id",
        "query_hmac",
        "exception",
        "cardinality_cap",
        "other",
    }
)
REDACTION_ACTION_VALUES = frozenset({"drop", "hash", "tokenize"})
OTHER = "other"

# Bounded workflow-name registry (a metric dimension, <= 12 constants). Names are code constants.
MAX_WORKFLOW_NAMES = 12
WORKFLOW_NAMES: set[str] = {
    "finagent_plan_execute",
    "deep_research",
    "advisor_compliance",
    "sequential",
    "concurrent",
    "group_chat",
    "handoff",
    "magentic",
    "react",
}


def register_workflow_name(name: str) -> None:
    """Register a constant workflow name (<= 12 total; a bounded metric dimension)."""
    import re

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise ValueError("workflow name must match [A-Za-z0-9_-]{1,64}")
    if name not in WORKFLOW_NAMES and len(WORKFLOW_NAMES) >= MAX_WORKFLOW_NAMES:
        raise ValueError("workflow name budget (12) exhausted")
    WORKFLOW_NAMES.add(name)


def coerce_workflow_name(name: object) -> str:
    return name if isinstance(name, str) and name in WORKFLOW_NAMES else OTHER


@dataclass(frozen=True)
class AttrSpec:
    name: str
    cls: str  # R | M | S | X
    budget: Optional[int] = None  # distinct values for M-class (None = unbounded / numeric)
    values: Optional[frozenset[str]] = None  # enum members, when bounded
    pii: str = "none"  # none | opaque_id | hashed | numeric


def _m(name: str, values: frozenset[str]) -> AttrSpec:
    return AttrSpec(name, "M", len(values), values)


class AccelAttr:
    """String constants (the only spelling call sites may use)."""

    APP = "accel.app"
    RUN_KIND = "accel.run_kind"
    MODEL_ROLE = "accel.model_role"
    SESSION_HASH = "accel.session.hash"
    WORKFLOW_NAME = "accel.workflow.name"
    WORKFLOW_RUN_ID = "accel.workflow.run_id"
    WORKFLOW_RESUMED = "accel.workflow.resumed"
    WORKFLOW_OUTCOME = "accel.workflow.outcome"
    CHECKPOINT_ID = "accel.checkpoint.id"
    CHECKPOINT_SCHEMA_VERSION = "accel.checkpoint.schema_version"
    TOOL_APPROVAL_MODE = "accel.tool.approval_mode"
    TOOL_OUTCOME = "accel.tool.outcome"
    IQ_KIND = "accel.iq.kind"
    IQ_BACKEND = "accel.iq.backend"
    IQ_FALLBACK = "accel.iq.fallback"
    IQ_FALLBACK_REASON = "accel.iq.fallback_reason"
    IQ_FALLBACK_FROM = "accel.iq.fallback_from"
    IQ_ACL_MODE = "accel.iq.acl_mode"
    IQ_KNOWLEDGE_BASE = "accel.iq.knowledge_base"
    IQ_RESULTS_COUNT = "accel.iq.results.count"
    IQ_CITATIONS_COUNT = "accel.iq.citations.count"
    IQ_OUTCOME = "accel.iq.outcome"
    IQ_QUERY_LENGTH_BUCKET = "accel.iq.query.length_bucket"
    IQ_QUERY_HMAC = "accel.iq.query.hmac"
    HITL_PHASE = "accel.hitl.phase"
    HITL_KIND = "accel.hitl.kind"
    HITL_DECISION = "accel.hitl.decision"
    HITL_SESSION_BINDING = "accel.hitl.session_binding"
    HITL_APPROVAL_ID = "accel.hitl.approval_id"
    HITL_AUDIT_RECORD_ID = "accel.hitl.audit_record_id"
    HITL_WAIT_SECONDS = "accel.hitl.wait.seconds"
    HITL_PAYLOAD_SHA256 = "accel.hitl.payload.sha256"
    MCP_AUTH = "accel.mcp.auth"
    MCP_OUTCOME = "accel.mcp.outcome"
    WS_ENDPOINT = "accel.ws.endpoint"
    WS_CLOSE_CODE = "accel.ws.close_code"
    SPEECH_LOCALE = "accel.advisor.speech.locale"
    SPEECH_AUTH = "accel.advisor.speech.auth"
    INSIGHT_KIND = "accel.advisor.insight_kind"
    ADVISOR_OUTCOME = "accel.advisor.outcome"
    PII_ENTITIES_COUNT = "accel.pii.entities.count"
    HOSTED_PROTOCOL = "accel.hosted.protocol"
    HOSTED_AGENT_VERSION = "accel.hosted.agent_version"
    REDACTION_RULE = "accel.redaction.rule"
    REDACTION_ACTION = "accel.redaction.action"
    OBS_MODE = "accel.obs.mode"
    OBS_SENSITIVE_DATA = "accel.obs.sensitive_data"
    OBS_SAMPLER = "accel.obs.sampler"
    OBS_INSTRUMENTED = "accel.obs.instrumented"
    OBS_REQUESTED = "accel.obs.requested"
    OBS_REASON = "accel.obs.reason"
    OBS_EXPORTER = "accel.obs.exporter"
    # GenAI / MCP semconv names used by the helpers
    GEN_AI_OPERATION = "gen_ai.operation.name"
    GEN_AI_AGENT_NAME = "gen_ai.agent.name"
    GEN_AI_TOOL_NAME = "gen_ai.tool.name"
    GEN_AI_TOOL_TYPE = "gen_ai.tool.type"
    GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
    GEN_AI_TOKEN_TYPE = "gen_ai.token.type"
    GEN_AI_PROVIDER = "gen_ai.provider.name"
    ERROR_TYPE = "error.type"
    MCP_METHOD = "mcp.method.name"
    MCP_SERVER_ALIAS = "mcp.server.alias"
    MCP_PROTOCOL_VERSION = "mcp.protocol.version"
    USER_ID = "user.id"
    MESSAGING_SYSTEM = "messaging.system"
    MESSAGING_DESTINATION = "messaging.destination.name"


_REGISTRY_LIST: tuple[AttrSpec, ...] = (
    _m(AccelAttr.APP, APP_VALUES),
    _m(AccelAttr.RUN_KIND, RUN_KIND_VALUES),
    _m(AccelAttr.MODEL_ROLE, MODEL_ROLE_VALUES),
    AttrSpec(AccelAttr.SESSION_HASH, "S", None, None, "hashed"),
    AttrSpec(AccelAttr.WORKFLOW_NAME, "M", 12),
    AttrSpec(AccelAttr.WORKFLOW_RUN_ID, "S", None, None, "opaque_id"),
    AttrSpec(AccelAttr.WORKFLOW_RESUMED, "M", 2),
    _m(AccelAttr.WORKFLOW_OUTCOME, WORKFLOW_OUTCOME_VALUES),
    AttrSpec(AccelAttr.CHECKPOINT_ID, "S", None, None, "opaque_id"),
    AttrSpec(AccelAttr.CHECKPOINT_SCHEMA_VERSION, "M", 2),
    _m(AccelAttr.TOOL_APPROVAL_MODE, TOOL_APPROVAL_MODE_VALUES),
    _m(AccelAttr.TOOL_OUTCOME, TOOL_OUTCOME_VALUES),
    _m(AccelAttr.IQ_KIND, IQ_KIND_VALUES),
    _m(AccelAttr.IQ_BACKEND, IQ_BACKEND_VALUES),
    AttrSpec(AccelAttr.IQ_FALLBACK, "M", 2),
    _m(AccelAttr.IQ_FALLBACK_REASON, IQ_FALLBACK_REASON_VALUES),
    _m(AccelAttr.IQ_FALLBACK_FROM, IQ_BACKEND_VALUES),
    _m(AccelAttr.IQ_ACL_MODE, IQ_ACL_MODE_VALUES),
    AttrSpec(AccelAttr.IQ_KNOWLEDGE_BASE, "M", 10),
    AttrSpec(AccelAttr.IQ_RESULTS_COUNT, "S", None, None, "numeric"),
    AttrSpec(AccelAttr.IQ_CITATIONS_COUNT, "S", None, None, "numeric"),
    _m(AccelAttr.IQ_OUTCOME, IQ_OUTCOME_VALUES),
    _m(AccelAttr.IQ_QUERY_LENGTH_BUCKET, IQ_QUERY_LENGTH_BUCKETS),
    AttrSpec(AccelAttr.IQ_QUERY_HMAC, "S", None, None, "hashed"),  # default OFF (COND-PRIV-08)
    _m(AccelAttr.HITL_PHASE, HITL_PHASE_VALUES),
    _m(AccelAttr.HITL_KIND, HITL_KIND_VALUES),
    _m(AccelAttr.HITL_DECISION, HITL_DECISION_VALUES),
    _m(AccelAttr.HITL_SESSION_BINDING, HITL_BINDING_VALUES),
    AttrSpec(AccelAttr.HITL_APPROVAL_ID, "S", None, None, "opaque_id"),
    AttrSpec(AccelAttr.HITL_AUDIT_RECORD_ID, "S", None, None, "opaque_id"),
    AttrSpec(AccelAttr.HITL_WAIT_SECONDS, "S", None, None, "numeric"),
    AttrSpec(AccelAttr.HITL_PAYLOAD_SHA256, "S", None, None, "hashed"),
    _m(AccelAttr.MCP_AUTH, MCP_AUTH_VALUES),
    _m(AccelAttr.MCP_OUTCOME, MCP_OUTCOME_VALUES),
    _m(AccelAttr.WS_ENDPOINT, WS_ENDPOINT_VALUES),
    AttrSpec(AccelAttr.WS_CLOSE_CODE, "M", 8),
    _m(AccelAttr.SPEECH_LOCALE, SPEECH_LOCALE_VALUES),
    AttrSpec(AccelAttr.SPEECH_AUTH, "M", 1, frozenset({"entra"})),
    _m(AccelAttr.INSIGHT_KIND, INSIGHT_KIND_VALUES),
    _m(AccelAttr.ADVISOR_OUTCOME, ADVISOR_OUTCOME_VALUES),
    AttrSpec(AccelAttr.PII_ENTITIES_COUNT, "S", None, None, "numeric"),
    _m(AccelAttr.HOSTED_PROTOCOL, HOSTED_PROTOCOL_VALUES),
    AttrSpec(AccelAttr.HOSTED_AGENT_VERSION, "S", None, None, "opaque_id"),
    _m(AccelAttr.REDACTION_RULE, REDACTION_RULE_VALUES),
    _m(AccelAttr.REDACTION_ACTION, REDACTION_ACTION_VALUES),
    AttrSpec(AccelAttr.OBS_MODE, "S"),
    AttrSpec(AccelAttr.OBS_SENSITIVE_DATA, "S"),
    AttrSpec(AccelAttr.OBS_SAMPLER, "S"),
    AttrSpec(AccelAttr.OBS_INSTRUMENTED, "S"),
    AttrSpec(AccelAttr.OBS_REQUESTED, "S"),
    AttrSpec(AccelAttr.OBS_REASON, "S"),
    AttrSpec(AccelAttr.OBS_EXPORTER, "S"),
    _m(AccelAttr.GEN_AI_OPERATION, OPERATION_VALUES),
    AttrSpec(AccelAttr.GEN_AI_AGENT_NAME, "S", 40),
    AttrSpec(AccelAttr.GEN_AI_TOOL_NAME, "S", 60),
    _m(AccelAttr.GEN_AI_TOOL_TYPE, TOOL_TYPE_VALUES),
    AttrSpec(AccelAttr.GEN_AI_REQUEST_MODEL, "M", 8),
    AttrSpec(AccelAttr.GEN_AI_TOKEN_TYPE, "M", 2, frozenset({"input", "output"})),
    AttrSpec(AccelAttr.GEN_AI_PROVIDER, "M", 2),
    AttrSpec(AccelAttr.ERROR_TYPE, "M", 20),
    _m(AccelAttr.MCP_METHOD, MCP_METHOD_VALUES),
    _m(AccelAttr.MCP_SERVER_ALIAS, MCP_SERVER_ALIAS_VALUES),
    AttrSpec(AccelAttr.MCP_PROTOCOL_VERSION, "M", 3),
    AttrSpec(AccelAttr.USER_ID, "S", None, None, "hashed"),  # emitted only when OBS_EMIT_PSEUDONYMOUS_USER_ID
    AttrSpec(AccelAttr.MESSAGING_SYSTEM, "M", 2),
    AttrSpec(AccelAttr.MESSAGING_DESTINATION, "M", 6),
)

ATTRIBUTE_REGISTRY: Mapping[str, AttrSpec] = {spec.name: spec for spec in _REGISTRY_LIST}

#: Resource attributes (class R) are set once on the Resource, not per span.
RESOURCE_ATTRIBUTES = (
    "service.name",
    "service.version",
    "service.namespace",
    "service.instance.id",
    "deployment.environment",
)


def coerce_enum(attr: str, value: object) -> str:
    """Coerce ``value`` to the attribute's bounded enum, else ``"other"`` (never the raw string)."""
    spec = ATTRIBUTE_REGISTRY.get(attr)
    text = str(value).strip().lower() if value is not None else ""
    if spec is None or spec.values is None:
        return text or OTHER
    if str(value) in spec.values:
        return str(value)
    return text if text in spec.values else OTHER


def is_registered(attr: str) -> bool:
    return attr in ATTRIBUTE_REGISTRY


def metric_dimensions() -> frozenset[str]:
    """All attribute names permitted as a metric dimension (class M)."""
    return frozenset(name for name, spec in ATTRIBUTE_REGISTRY.items() if spec.cls == "M")
