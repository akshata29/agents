"""Planner for the advisor productivity workflow (GA, P02-T04).

A deliberately **deterministic** planner: the workflow templates are fixed, reviewable data, so no model is called to
produce them. The previous implementation reported steps as "completed" after sleeping/simulating them; this version only
*plans* (``status: "planned"``) and never claims a step was executed. Execution is performed by
:class:`~app.services.orchestration_service.OrchestrationService`.

Data order (COND-PRIV-02) is part of every plan and is validated by :func:`validate_plan`:

    transcription (Azure AI Speech) -> pii_redaction (managed Azure AI Language PII) -> {sentiment, entity_pii, summary}

No LLM-facing step may depend directly on ``transcription``. Recommendations are on-demand only, are bound to the
advisor-confirmed structured profile (``requires: confirmed_client_profile``) and do not depend on sentiment (COND-RAI-02).
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Dict, List, Optional

import structlog

from .common import utc_now_iso

logger = structlog.get_logger(__name__)

TRANSCRIPTION = "transcription"
PII_REDACTION = "pii_redaction"
#: Steps that call a language model; each must be downstream of ``pii_redaction`` and never of raw ``transcription``.
LLM_STEPS = frozenset({"sentiment", "entity_pii", "recommendations", "summary"})
SUPPORTED_WORKFLOWS = ("standard_advisor_session", "compliance_review", "quick_analysis", "full_analysis")


class PlanValidationError(ValueError):
    """A workflow plan violates the data-order or recommendation-binding rules."""


def _transcription_step(description: str = "Real-time speech transcription (Azure AI Speech, Entra auth)") -> Dict[str, Any]:
    return {
        "id": TRANSCRIPTION,
        "agent": "speech_transcription",
        "description": description,
        "mode": "continuous",
        "required": True,
        "dependencies": [],
        "output_handling": "raw text stays in process memory only and is handed only to pii_redaction",
    }


def _redaction_step() -> Dict[str, Any]:
    return {
        "id": PII_REDACTION,
        "agent": "pii_redaction",
        "description": "Managed Azure AI Language PII redaction (fail-closed: a failed segment is quarantined, never forwarded)",
        "mode": "triggered",
        "trigger": "transcription_update",
        "required": True,
        "dependencies": [TRANSCRIPTION],
    }


def _step(step_id: str, agent: str, description: str, *, mode: str, trigger: str, required: bool,
          dependencies: List[str], **extra: Any) -> Dict[str, Any]:
    step = {
        "id": step_id,
        "agent": agent,
        "description": description,
        "mode": mode,
        "trigger": trigger,
        "required": required,
        "dependencies": dependencies,
    }
    step.update(extra)
    return step


def validate_plan(plan: Dict[str, Any]) -> None:
    """Raise :class:`PlanValidationError` when a plan lets raw transcript reach an LLM step or couples recommendations to sentiment."""
    steps = {step["id"]: step for step in plan.get("steps", [])}
    for step_id, step in steps.items():
        deps = set(step.get("dependencies", []))
        unknown = deps - set(steps)
        if unknown:
            raise PlanValidationError(f"step {step_id} depends on unknown step(s) {sorted(unknown)}")
        if step_id in LLM_STEPS:
            if PII_REDACTION not in deps:
                raise PlanValidationError(f"LLM step {step_id} must depend on {PII_REDACTION}")
            if TRANSCRIPTION in deps:
                raise PlanValidationError(f"LLM step {step_id} must not depend directly on {TRANSCRIPTION}")
    recommendations = steps.get("recommendations")
    if recommendations is not None:
        if recommendations.get("mode") != "on_demand":
            raise PlanValidationError("recommendations must be on_demand (no automatic trigger)")
        if "sentiment" in recommendations.get("dependencies", []):
            raise PlanValidationError("recommendations must not depend on sentiment")
        if "confirmed_client_profile" not in recommendations.get("requires", []):
            raise PlanValidationError("recommendations must require the confirmed client profile")


class PlannerAgent:
    """Deterministic workflow planner (no model, no simulated execution)."""

    def __init__(self, settings: Optional[Any] = None) -> None:
        self.settings = settings
        self.name = "planner_agent"
        self.description = "Plans the advisor productivity workflow and its privacy-ordered agent dependencies"
        logger.info("planner.initialized")

    def get_capabilities(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "version": "2.0.0",
            "capabilities": ["workflow_planning", "dependency_validation", "privacy_order_enforcement"],
            "supported_workflows": list(SUPPORTED_WORKFLOWS),
            "uses_model": False,
            "executes_steps": False,
            "data_order": [TRANSCRIPTION, PII_REDACTION, "llm_agents"],
        }

    # ------------------------------------------------------------------------------------------ planning
    async def run(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        """Return the validated plan. Nothing is executed, so ``steps_completed`` is always empty."""
        try:
            plan = self.build_plan(input_data.get("workflow_type", "standard_advisor_session"), input_data)
        except (ValueError, KeyError) as exc:
            return {"status": "failed", "error": str(exc), "supported_workflows": list(SUPPORTED_WORKFLOWS)}
        return {
            "plan": plan,
            "status": "planned",
            "steps_completed": [],
            "results": {},
            "errors": [],
            "note": "Plan only: steps are executed by the orchestration service, not by the planner.",
        }

    async def run_stream(self, input_data: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
        try:
            plan = self.build_plan(input_data.get("workflow_type", "standard_advisor_session"), input_data)
        except (ValueError, KeyError) as exc:
            yield {"type": "error", "status": "failed", "error": str(exc), "timestamp": utc_now_iso()}
            return
        yield {"type": "plan_generated", "plan": plan, "timestamp": utc_now_iso()}
        yield {"type": "plan_only", "executed": False, "timestamp": utc_now_iso()}

    def build_plan(self, workflow_type: str, input_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Build and validate the plan for ``workflow_type`` (``ValueError`` for an unknown type or missing session id)."""
        data = input_data or {}
        session_id = data.get("session_id")
        if not session_id:
            raise ValueError("session_id is required")
        if workflow_type not in SUPPORTED_WORKFLOWS:
            raise ValueError(f"unsupported workflow_type (expected one of {', '.join(SUPPORTED_WORKFLOWS)})")
        auto_summary = bool(data.get("auto_summary", True))
        enable_entities = bool(data.get("enable_pii_detection", True))

        def sentiment(description: str, trigger: str = "redacted_segment_ready") -> Dict[str, Any]:
            return _step(
                "sentiment", "investment_sentiment", description, mode="triggered", trigger=trigger, required=True,
                dependencies=[PII_REDACTION],
            )

        def entity(description: str, required: bool, trigger: str = "redacted_segment_ready") -> Dict[str, Any]:
            return _step(
                "entity_pii", "entity_pii", description, mode="triggered", trigger=trigger, required=required,
                dependencies=[PII_REDACTION],
            )

        recommendations = _step(
            "recommendations",
            "investment_recommendation",
            "Draft recommendations bound to the advisor-confirmed structured profile (abstains when facts are missing)",
            mode="on_demand",
            trigger="manual",
            required=False,
            dependencies=[PII_REDACTION],
            requires=["confirmed_client_profile"],
            release="draft_pending_approval",
        )

        templates: Dict[str, Dict[str, Any]] = {
            "standard_advisor_session": {
                "name": "Standard Advisor Session",
                "description": "Full workflow for advisor-client meetings",
                "steps": [
                    _transcription_step(),
                    _redaction_step(),
                    sentiment("Analyze conversation sentiment (advisor coaching context only)"),
                    entity("Extract entities and PII indicators from redacted text", enable_entities),
                    recommendations,
                    _step(
                        "summary", "investment_summarization", "Generate session summary",
                        mode="end_of_session" if auto_summary else "on_demand",
                        trigger="session_end" if auto_summary else "manual",
                        required=auto_summary,
                        dependencies=[PII_REDACTION, "sentiment", "entity_pii"],
                    ),
                ],
            },
            "compliance_review": {
                "name": "Compliance Review",
                "description": "Focus on compliance and PII detection",
                "steps": [
                    _transcription_step("Transcribe conversation"),
                    _redaction_step(),
                    entity("Extract entities and PII indicators from redacted text", True, "transcription_complete"),
                    sentiment("Analyze compliance risk", "transcription_complete"),
                    _step(
                        "summary", "investment_summarization", "Compliance-focused summary",
                        mode="end_of_session", trigger="session_end", required=True,
                        dependencies=[PII_REDACTION, "sentiment", "entity_pii"],
                        config={"persona": "compliance"},
                    ),
                ],
            },
            "quick_analysis": {
                "name": "Quick Analysis",
                "description": "Fast sentiment analysis",
                "steps": [
                    _transcription_step("Transcribe conversation"),
                    _redaction_step(),
                    sentiment("Quick sentiment analysis", "transcription_complete"),
                ],
            },
            "full_analysis": {
                "name": "Full Analysis",
                "description": "Complete analysis with all agents",
                "steps": [
                    _transcription_step(),
                    _redaction_step(),
                    sentiment("Comprehensive sentiment analysis (advisor coaching context only)"),
                    entity("Extract all entities and PII indicators from redacted text", True),
                    recommendations,
                    _step(
                        "summary", "investment_summarization", "Multi-persona summary",
                        mode="end_of_session", trigger="session_end", required=True,
                        dependencies=[PII_REDACTION, "sentiment", "entity_pii"],
                        config={"personas": ["advisor", "compliance", "client"]},
                    ),
                ],
            },
        }
        template = templates[workflow_type]
        plan = {
            "workflow_type": workflow_type,
            "name": template["name"],
            "description": template["description"],
            "session_id": session_id,
            "steps": template["steps"],
            "data_order": [TRANSCRIPTION, PII_REDACTION, "llm_agents"],
            "created_at": utc_now_iso(),
        }
        validate_plan(plan)
        return plan

    #: Back-compat alias for the former private name.
    _generate_plan = build_plan


__all__ = ["LLM_STEPS", "PII_REDACTION", "PlanValidationError", "PlannerAgent", "SUPPORTED_WORKFLOWS", "TRANSCRIPTION", "validate_plan"]
