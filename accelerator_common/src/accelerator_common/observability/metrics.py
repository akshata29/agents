"""Metric instrument registry M1-M13 with allow-listed dimensions and series budgets.

Plan section 2.3. All bespoke instruments are created once through :class:`MetricsRegistry`;
call sites pass typed attribute values, unknown enum values are coerced to ``other`` and any
attribute not on the instrument's allow-list is dropped (and counted in M12). Views enforce the
same allow-list inside the SDK, so MAF-emitted metrics (M1/M2) cannot add dimensions either.

Cardinality: each instrument has a series budget (M1 <= 500, M4 <= 600, ...). The registry also
caps *distinct attribute sets per instrument* at the budget: a new combination beyond the cap is
dropped and counted (rule ``cardinality_cap``), so a bug can never exhaust the 1,000-series
namespace cap.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence

from accelerator_common.observability.attributes import (
    ATTRIBUTE_REGISTRY,
    OTHER,
    AccelAttr,
    coerce_enum,
    coerce_workflow_name,
)
from accelerator_common.observability.redaction import scrub_text

logger = logging.getLogger(__name__)

HISTOGRAM = "histogram"
COUNTER = "counter"
UP_DOWN = "up_down_counter"


@dataclass(frozen=True)
class MetricSpec:
    id: str
    name: str
    unit: str
    kind: str
    attributes: tuple[str, ...]
    budget: int  # maximum distinct series
    description: str = ""
    emitted_by: str = "accelerator"  # "maf" for GenAI semconv instruments we only constrain with Views
    boundaries: Optional[tuple[float, ...]] = None


A = AccelAttr
METRICS: tuple[MetricSpec, ...] = (
    MetricSpec(
        "M1", "gen_ai.client.token.usage", "{token}", HISTOGRAM,
        (A.GEN_AI_OPERATION, A.GEN_AI_PROVIDER, A.GEN_AI_TOKEN_TYPE, A.GEN_AI_REQUEST_MODEL, A.APP, A.MODEL_ROLE),
        500, "GenAI token usage (MAF/semconv)", emitted_by="maf",
    ),
    MetricSpec(
        "M2", "gen_ai.client.operation.duration", "s", HISTOGRAM,
        (A.GEN_AI_OPERATION, A.GEN_AI_PROVIDER, A.GEN_AI_REQUEST_MODEL, A.APP, A.MODEL_ROLE, A.ERROR_TYPE),
        600, "GenAI operation duration (MAF/semconv)", emitted_by="maf",
    ),
    MetricSpec(
        "M3", "accel.workflow.run.duration", "s", HISTOGRAM,
        (A.APP, A.WORKFLOW_NAME, A.WORKFLOW_OUTCOME, A.WORKFLOW_RESUMED), 960, "Workflow run duration",
    ),
    MetricSpec(
        "M4", "accel.tool.calls", "{call}", COUNTER,
        (A.APP, A.GEN_AI_TOOL_NAME, A.TOOL_OUTCOME, A.TOOL_APPROVAL_MODE), 600, "Tool calls",
    ),
    MetricSpec(
        "M5", "accel.mcp.client.request.duration", "s", HISTOGRAM,
        (A.MCP_SERVER_ALIAS, A.MCP_METHOD, A.MCP_OUTCOME), 150, "MCP client request duration",
    ),
    MetricSpec(
        "M6", "accel.iq.retrieve.duration", "s", HISTOGRAM,
        (A.APP, A.IQ_KIND, A.IQ_BACKEND, A.IQ_OUTCOME, A.IQ_FALLBACK), 200, "IQ retrieval duration",
    ),
    MetricSpec(
        "M7", "accel.iq.retrieve.fallbacks", "{fallback}", COUNTER,
        (A.APP, A.IQ_KIND, A.IQ_FALLBACK_FROM, A.IQ_FALLBACK_REASON), 200, "IQ retrieval fallbacks",
    ),
    MetricSpec(
        "M8", "accel.hitl.approvals", "{approval}", COUNTER,
        (A.APP, A.HITL_KIND, A.HITL_DECISION, A.HITL_SESSION_BINDING), 150, "HITL approvals",
    ),
    MetricSpec(
        "M9", "accel.hitl.approval.wait.duration", "s", HISTOGRAM,
        (A.APP, A.HITL_KIND, A.HITL_DECISION), 150, "HITL approval wait (from audit timestamps)",
        boundaries=(1, 5, 30, 60, 300, 900, 3600, 14400, 86400, 259200, 604800),
    ),
    MetricSpec(
        "M10", "accel.advisor.speech_to_insight.duration", "s", HISTOGRAM,
        (A.INSIGHT_KIND, A.SPEECH_LOCALE, A.ADVISOR_OUTCOME), 72, "Speech final -> first insight",
        boundaries=(0.25, 0.5, 1, 2, 3, 5, 8, 13, 21, 34),
    ),
    MetricSpec("M11", "accel.advisor.sessions.active", "{session}", UP_DOWN, (A.SPEECH_LOCALE,), 6, "Active advisor sessions"),
    MetricSpec(
        "M12", "accel.telemetry.dropped_attributes", "{attribute}", COUNTER, (A.APP, A.REDACTION_RULE), 100,
        "Attributes dropped by allow-list / redaction",
    ),
    MetricSpec(
        "M13", "accel.redaction.applied", "{redaction}", COUNTER, (A.APP, A.REDACTION_RULE, A.REDACTION_ACTION), 300,
        "Redactions applied",
    ),
)
METRIC_BY_ID: Mapping[str, MetricSpec] = {m.id: m for m in METRICS}
METRIC_BY_NAME: Mapping[str, MetricSpec] = {m.name: m for m in METRICS}

_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:/<>=-]{1,64}$")


def _bounded_label(value: Any) -> str:
    """Free-text-safe label for non-enum dimensions (tool names, model aliases, KB aliases).

    Anything that is not a short identifier-like token, or that the redaction scrubbers would
    change (SSN/JWT/e-mail/file-name shapes), becomes ``other`` - never the raw string.
    """
    if not isinstance(value, str) or not _LABEL_RE.match(value) or scrub_text(value) != value:
        return OTHER
    return value


def _view_supports_cardinality_limit() -> bool:
    import inspect

    from opentelemetry.sdk.metrics.view import View

    return "aggregation_cardinality_limit" in inspect.signature(View.__init__).parameters


def build_views(extra_views: Sequence[Any] = ()) -> list[Any]:
    """SDK ``View`` objects restricting every instrument to its allow-listed attribute keys.

    Each view also carries ``aggregation_cardinality_limit = MetricSpec.budget`` (when the SDK
    supports it), so MAF-emitted M1/M2 are series-capped inside the SDK exactly like the
    registry caps bespoke instruments; overflow collapses into the SDK overflow series.
    """
    from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View

    limit_supported = _view_supports_cardinality_limit()
    views: list[Any] = []
    for spec in METRICS:
        kwargs: Dict[str, Any] = {"instrument_name": spec.name, "attribute_keys": set(spec.attributes)}
        if spec.boundaries is not None:
            kwargs["aggregation"] = ExplicitBucketHistogramAggregation(spec.boundaries)
        if limit_supported:
            # the SDK adds one overflow series on top of the limit; keep total series <= budget
            kwargs["aggregation_cardinality_limit"] = max(spec.budget - 1, 1)
        views.append(View(**kwargs))
    views.extend(extra_views)
    return views


def attribute_budget(key: str) -> Optional[int]:
    """Distinct-value budget for a metric attribute (``AttrSpec.budget``), ``None`` if unbounded."""
    attr_spec = ATTRIBUTE_REGISTRY.get(key)
    return attr_spec.budget if attr_spec is not None else None


class MetricsRegistry:
    """Typed recording facade over an OpenTelemetry ``Meter``."""

    def __init__(self, meter: Any, *, app: str = "finagent") -> None:
        self._meter = meter
        self._app = coerce_enum(A.APP, app)
        self._instruments: Dict[str, Any] = {}
        self._seen: Dict[str, set[tuple]] = {}
        self._attr_values: Dict[str, set[str]] = {}
        self._lock = threading.Lock()

    # -- instrument creation ------------------------------------------------------------
    def _instrument(self, spec: MetricSpec) -> Any:
        inst = self._instruments.get(spec.id)
        if inst is not None:
            return inst
        if spec.kind == HISTOGRAM:
            kwargs: Dict[str, Any] = {"unit": spec.unit, "description": spec.description}
            inst = self._meter.create_histogram(spec.name, **kwargs)
        elif spec.kind == COUNTER:
            inst = self._meter.create_counter(spec.name, unit=spec.unit, description=spec.description)
        else:
            inst = self._meter.create_up_down_counter(spec.name, unit=spec.unit, description=spec.description)
        self._instruments[spec.id] = inst
        return inst

    # -- attribute hygiene --------------------------------------------------------------
    def clean_attributes(self, spec: MetricSpec, attributes: Optional[Mapping[str, Any]]) -> tuple[dict[str, Any], int]:
        allowed = set(spec.attributes)
        cleaned: dict[str, Any] = {}
        dropped = 0
        source = dict(attributes or {})
        if A.APP in allowed:
            source.setdefault(A.APP, self._app)
        for key, value in source.items():
            if key not in allowed:
                dropped += 1
                continue
            attr_spec = ATTRIBUTE_REGISTRY.get(key)
            if key == A.WORKFLOW_NAME:
                cleaned[key] = coerce_workflow_name(value)
            elif attr_spec is not None and attr_spec.values is not None:
                cleaned[key] = coerce_enum(key, value)
            elif isinstance(value, bool):
                cleaned[key] = value
            elif isinstance(value, (int, float)):
                cleaned[key] = value
            else:
                label = _bounded_label(value)
                budget = attr_spec.budget if attr_spec is not None else None
                cleaned[key] = self._enforce_attribute_budget(key, label, budget)
        return cleaned, dropped

    def _enforce_attribute_budget(self, key: str, label: str, budget: Optional[int]) -> str:
        """Cap distinct values per attribute at ``AttrSpec.budget``; overflow becomes ``other``."""
        if budget is None or label == OTHER:
            return label
        with self._lock:
            seen = self._attr_values.setdefault(key, set())
            if label in seen:
                return label
            if len(seen) >= budget:
                return OTHER
            seen.add(label)
            return label

    def _within_budget(self, spec: MetricSpec, cleaned: Mapping[str, Any]) -> bool:
        key = tuple(sorted((k, str(v)) for k, v in cleaned.items()))
        with self._lock:
            seen = self._seen.setdefault(spec.id, set())
            if key in seen:
                return True
            if len(seen) >= spec.budget:
                return False
            seen.add(key)
            return True

    # -- recording ----------------------------------------------------------------------
    def record(self, metric_id: str, value: float = 1, attributes: Optional[Mapping[str, Any]] = None) -> bool:
        """Record ``value``; returns ``False`` when the point was dropped by the cardinality cap."""
        spec = METRIC_BY_ID[metric_id]
        cleaned, dropped = self.clean_attributes(spec, attributes)
        if dropped and spec.id != "M12":
            self._count_dropped("unregistered", dropped)
        if not self._within_budget(spec, cleaned):
            if spec.id != "M12":
                self._count_dropped("cardinality_cap", 1)
            return False
        inst = self._instrument(spec)
        if spec.kind == HISTOGRAM:
            inst.record(value, attributes=cleaned)
        else:
            inst.add(value, attributes=cleaned)
        return True

    def _count_dropped(self, rule: str, count: int) -> None:
        spec = METRIC_BY_ID["M12"]
        cleaned, _ = self.clean_attributes(spec, {A.REDACTION_RULE: rule})
        if self._within_budget(spec, cleaned):
            self._instrument(spec).add(count, attributes=cleaned)

    def count_redaction(self, rule: str, action: str = "drop") -> None:
        spec = METRIC_BY_ID["M13"]
        cleaned, _ = self.clean_attributes(spec, {A.REDACTION_RULE: rule, A.REDACTION_ACTION: action})
        if self._within_budget(spec, cleaned):
            self._instrument(spec).add(1, attributes=cleaned)

    # convenience wrappers (typed) -------------------------------------------------------
    def workflow_duration(self, seconds: float, *, workflow: str, outcome: str, resumed: bool = False) -> bool:
        return self.record(
            "M3", seconds, {A.WORKFLOW_NAME: workflow, A.WORKFLOW_OUTCOME: outcome, A.WORKFLOW_RESUMED: resumed}
        )

    def tool_call(self, *, tool: str, outcome: str, approval_mode: str) -> bool:
        return self.record("M4", 1, {A.GEN_AI_TOOL_NAME: tool, A.TOOL_OUTCOME: outcome, A.TOOL_APPROVAL_MODE: approval_mode})

    def hitl_decision(self, *, kind: str, decision: str, binding: str = "ok") -> bool:
        return self.record("M8", 1, {A.HITL_KIND: kind, A.HITL_DECISION: decision, A.HITL_SESSION_BINDING: binding})

    def hitl_wait(self, seconds: float, *, kind: str, decision: str) -> bool:
        return self.record("M9", seconds, {A.HITL_KIND: kind, A.HITL_DECISION: decision})
