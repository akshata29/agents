"""Investment recommendation agent (GA Microsoft Agent Framework, P02-T04).

Responsible-AI design (COND-RAI-02 / COND-RAI-06)
--------------------------------------------------
* **Selection is bound solely to the advisor-confirmed structured profile** (:mod:`app.models.profile_models`). Sentiment,
  "investment readiness", emotions and tone are never an input to product selection: this module has no parameter that
  accepts them, and the product-selection model call receives *only* the confirmed attribute values (never any transcript
  text), so there is nothing in that prompt from which a readiness/sentiment-driven choice could be made.
* **Abstain, do not invent.** When the profile is missing, unconfirmed or incomplete the agent returns a deterministic
  ``status: "abstained"`` result that names the missing facts. It does not call a model, guess a default risk tolerance
  or apply any product-suitability table (the previous category -> ``suitable_for`` risk lists were unreviewed rules and
  are removed).
* **Traceability.** Every product item must name the confirmed attributes it relies on (``profile_attributes_used``); an
  item that does not is dropped and counted, never shown.
* **Draft only.** Output is always ``released_to_client: false`` and, when approval is required (always in production),
  ``release_status: "draft_pending_approval"``. There is deliberately no release path here: durable approval and audit
  are a later unit (P03), so this is fail-closed and makes no durable-release claim.

Conversation text is used only by a *second*, separate call that produces advisor-facing education topics, next actions
and discussion guidance; it receives redacted text only (:class:`~app.privacy.redacted.RedactedSegment`), never the
profile or any sentiment signal, and its output cannot become a product item.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import structlog
from accelerator_common.foundry import ModelRole

from ..llm import JSON_OBJECT_FORMAT, AdvisorConfigError, AdvisorLLM
from ..models.profile_models import REQUIRED_PROFILE_FIELDS, ConfirmedClientProfile
from ..privacy.redacted import (
    RedactedSegment,
    RedactedText,
    join_segments,
    require_redacted,
    require_redacted_segments,
)
from .common import REDACTION_NOTICE, as_dict, as_list, clamp, enum_or, fit_segments, short_str, utc_now_iso, wrap_transcript

logger = structlog.get_logger(__name__)

#: Generic product *categories* the draft may discuss. These are labels, not eligibility rules.
PRODUCT_TYPES: Tuple[str, ...] = (
    "stock",
    "bond",
    "index_fund",
    "etf",
    "mutual_fund",
    "target_date_fund",
    "balanced_fund",
    "sector_fund",
    "real_estate",
    "alternative",
    "cash_equivalent",
)

RELEASE_DRAFT_PENDING_APPROVAL = "draft_pending_approval"
RELEASE_ADVISOR_REVIEW_ONLY = "advisor_review_only"
STATUS_DRAFT = "draft"
STATUS_ABSTAINED = "abstained"

_RISK_LEVELS = {"low", "low_to_moderate", "moderate", "moderate_to_high", "high", "very_high"}
_CONSERVATIVE_RISK_LEVELS = {"low", "low_to_moderate", "moderate"}
_PRIORITY = {"high", "medium", "low"}
_PRIORITY_ORDER = {"high": 3, "medium": 2, "low": 1}
_RESOURCE_TYPES = {"article", "video", "tool", "meeting", "course"}
_TIMELINES = {"immediate", "this_week", "this_month", "next_meeting"}
_RESPONSIBLE = {"advisor", "client", "both"}
_FLAG_SEVERITY_BLOCKING = {"critical", "high"}
_MAX_PRODUCTS = 6
_MAX_ITEMS = 8
_MAX_EXCERPT_CHARS = 60_000

_PRODUCT_SYSTEM = (
    "You help a licensed human financial advisor prepare DRAFT discussion points about general product categories. "
    "You receive only advisor-confirmed structured profile attributes. Base every item strictly on those attributes: do "
    "not infer or assume any other fact about the client, do not name specific securities, funds, issuers or tickers, "
    "and do not state expected returns, performance figures, probabilities or guarantees. Your output is reviewed by the "
    "advisor and a compliance reviewer before anything is shared with a client. Respond with a single JSON object and "
    "nothing else."
)
_GUIDANCE_SYSTEM = (
    "You help a financial advisor prepare for the next conversation: education topics, next actions and questions to "
    "explore. You do not recommend products and you do not assess the client's risk tolerance, suitability or product "
    f"eligibility. {REDACTION_NOTICE} Respond with a single JSON object and nothing else."
)


def _strings(value: Any, limit: int = _MAX_ITEMS, size: int = 400) -> List[str]:
    return [short_str(item, size) for item in as_list(value)[:limit] if isinstance(item, (str, int, float)) and str(item)]


def _sorted_by_priority(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    def confidence(item: Dict[str, Any]) -> float:
        value = item.get("confidence")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            return 0.0
        return float(value)

    return sorted(
        items,
        key=lambda item: (_PRIORITY_ORDER.get(str(item.get("priority")).lower(), 1), confidence(item)),
        reverse=True,
    )


def _normalise_product(raw: Any) -> Optional[Dict[str, Any]]:
    """One model product item -> contract item, or ``None`` when it is not traceable to the confirmed profile."""
    item = as_dict(raw)
    product_type = enum_or(item.get("type"), set(PRODUCT_TYPES), "")
    text = short_str(item.get("recommendation"), 500)
    used = [
        name
        for name in dict.fromkeys(str(entry).strip().lower() for entry in as_list(item.get("profile_attributes_used")))
        if name in REQUIRED_PROFILE_FIELDS
    ]
    if not product_type or not text or not used:
        return None
    normalised: Dict[str, Any] = {
        "type": product_type,
        "category": "product",
        "recommendation": text,
        "rationale": short_str(item.get("rationale"), 800),
        "risk_level": enum_or(item.get("risk_level"), _RISK_LEVELS, "unspecified"),
        "priority": enum_or(item.get("priority"), _PRIORITY, "medium"),
        "profile_attributes_used": used,
        "implementation_steps": _strings(item.get("implementation_steps"), 6, 300),
        "expected_outcome": short_str(item.get("expected_outcome"), 400),
        "disclosure_required": bool(item.get("disclosure_required", True)),
        "compliance_notes": _strings(item.get("compliance_notes"), 6, 300),
    }
    confidence = clamp(item.get("confidence"), 0.0, 1.0)
    if confidence is not None:
        normalised["confidence"] = confidence
    return normalised


def _normalise_guidance(raw: Dict[str, Any]) -> Dict[str, Any]:
    education = []
    for entry in as_list(raw.get("education_recommendations"))[:_MAX_ITEMS]:
        entry = as_dict(entry)
        if entry.get("topic"):
            education.append(
                {
                    "topic": short_str(entry.get("topic"), 200),
                    "resource_type": enum_or(entry.get("resource_type"), _RESOURCE_TYPES, "article"),
                    "description": short_str(entry.get("description"), 500),
                    "priority": enum_or(entry.get("priority"), _PRIORITY, "medium"),
                    "estimated_time": short_str(entry.get("estimated_time"), 60),
                }
            )
    actions = []
    for entry in as_list(raw.get("next_best_actions"))[:_MAX_ITEMS]:
        entry = as_dict(entry)
        if entry.get("action"):
            actions.append(
                {
                    "action": short_str(entry.get("action"), 400),
                    "timeline": enum_or(entry.get("timeline"), _TIMELINES, "next_meeting"),
                    "responsible": enum_or(entry.get("responsible"), _RESPONSIBLE, "advisor"),
                    "expected_outcome": short_str(entry.get("expected_outcome"), 400),
                }
            )
    guidance = as_dict(raw.get("conversation_guidance"))
    return {
        "key_insights": _strings(raw.get("key_insights"), 5, 300),
        "education_recommendations": education,
        "next_best_actions": actions,
        "conversation_guidance": {
            "suggested_topics": _strings(guidance.get("suggested_topics"), 6, 200),
            "questions_to_explore": _strings(guidance.get("questions_to_explore"), 6, 300),
            "concerns_to_address": _strings(guidance.get("concerns_to_address"), 6, 300),
        },
        "summary": short_str(raw.get("summary"), 600),
    }


def _blocking_flags(compliance_flags: Optional[Sequence[Any]]) -> int:
    """How many caller-supplied conduct flags are critical/high (severity only; no free text is read)."""
    return sum(
        1
        for flag in (compliance_flags or [])
        if str(as_dict(flag).get("severity", "")).strip().lower() in _FLAG_SEVERITY_BLOCKING
    )


class InvestmentRecommendationAgent:
    """Profile-bound, abstaining, draft-only recommendation preparation for a human advisor."""

    product_types = PRODUCT_TYPES

    def __init__(
        self,
        settings: Any,
        llm: Optional[AdvisorLLM],
        name: str = "investment_recommendation",
        description: str = "Prepares draft, advisor-reviewed recommendations bound to the confirmed client profile",
    ) -> None:
        self.app_settings = settings
        self.name = name
        self.description = description
        # ``llm`` may be ``None``: the deterministic abstention path needs no model, so a missing model must not stop
        # the service from telling the advisor which profile facts are missing.
        self._llm = llm
        self._agents: Dict[str, Any] = {}

    def _require_llm(self) -> AdvisorLLM:
        if self._llm is None:
            raise AdvisorConfigError("model_not_configured")
        return self._llm

    @property
    def capabilities(self) -> List[str]:
        return [
            "profile_bound_product_category_drafts",
            "missing_fact_abstention",
            "education_recommendations",
            "next_best_actions",
            "conversation_guidance",
            "conduct_flag_safety_filter",
        ]

    def _agent(self, key: str, role: ModelRole, instructions: str) -> Any:
        if key not in self._agents:
            self._agents[key] = self._require_llm().build_agent(
                role, name=f"{self.name}_{key}", instructions=instructions, response_format=JSON_OBJECT_FORMAT
            )
        return self._agents[key]

    def _release_status(self) -> str:
        required = bool(getattr(self.app_settings, "approval_required", True))
        return RELEASE_DRAFT_PENDING_APPROVAL if required else RELEASE_ADVISOR_REVIEW_ONLY

    # ------------------------------------------------------------------------------------------ main entry point
    async def generate_recommendations(
        self,
        conversation_context: Union[RedactedText, Sequence[RedactedSegment], None] = None,
        session_id: Optional[str] = None,
        client_profile: Optional[ConfirmedClientProfile] = None,
        compliance_flags: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Prepare a *draft* recommendation set.

        ``conversation_context`` is redacted text/segments (optional; used only for the education/next-action call).
        ``client_profile`` is the advisor-confirmed structured profile; without a complete confirmed profile the result
        is a deterministic abstention and **no model is called**. ``compliance_flags`` may only *remove* higher-risk
        items and add a review note (conduct flags never select a product).
        """
        segments = self._segments(conversation_context)
        profile = client_profile if isinstance(client_profile, ConfirmedClientProfile) else None
        logger.info(
            "recommendations.generate",
            session_id=session_id,
            has_profile=profile is not None,
            profile_complete=bool(profile and profile.is_complete),
            segment_count=len(segments),
        )
        if profile is None or not profile.is_complete:
            return self._abstention(session_id, profile, segments)

        product_task = self._product_call(profile)
        guidance_task = self._guidance_call(segments) if segments else None
        if guidance_task is None:
            products_raw = await product_task
            guidance = _normalise_guidance({})
        else:
            products_raw, guidance_raw = await asyncio.gather(product_task, guidance_task)
            guidance = _normalise_guidance(guidance_raw)

        products: List[Dict[str, Any]] = []
        dropped = 0
        for item in as_list(products_raw.get("investment_recommendations")):
            normalised = _normalise_product(item)
            if normalised is None:
                dropped += 1
            else:
                products.append(normalised)
        limit = max(1, min(_MAX_PRODUCTS, int(getattr(self.app_settings, "max_recommendations_per_session", _MAX_PRODUCTS))))
        products = _sorted_by_priority(products)[:limit]

        considerations = _strings(products_raw.get("compliance_considerations"), 8, 400)
        flagged = _blocking_flags(compliance_flags)
        if flagged:
            products = [item for item in products if item.get("risk_level") in _CONSERVATIVE_RISK_LEVELS]
            considerations.insert(
                0,
                "Conduct concerns were flagged for this conversation. Only lower-risk categories are retained; "
                "compliance review is recommended before any recommendation is discussed with the client.",
            )

        summary = short_str(products_raw.get("summary"), 600) or guidance["summary"]
        result: Dict[str, Any] = {
            "status": STATUS_DRAFT,
            "release_status": self._release_status(),
            "released_to_client": False,
            "human_review_required": True,
            "selection_basis": "confirmed_client_profile",
            "overall_assessment": {"key_insights": guidance["key_insights"]},
            "investment_recommendations": products,
            "education_recommendations": guidance["education_recommendations"],
            "next_best_actions": guidance["next_best_actions"],
            "conversation_guidance": guidance["conversation_guidance"],
            "compliance_considerations": considerations,
            "summary": summary,
            "metadata": self._metadata(session_id, segments, profile_confirmed=True)
            | {"compliance_filtered": bool(flagged), "dropped_untraceable_items": dropped},
        }
        logger.info(
            "recommendations.generated",
            session_id=session_id,
            product_count=len(products),
            dropped_untraceable=dropped,
            compliance_filtered=bool(flagged),
        )
        return result

    # ------------------------------------------------------------------------------------------ model calls
    async def _product_call(self, profile: ConfirmedClientProfile) -> Dict[str, Any]:
        """Product selection input = the confirmed attribute values only (no transcript, no sentiment)."""
        attributes = json.dumps(profile.selection_attributes(), indent=2, sort_keys=True)
        types = "|".join(PRODUCT_TYPES)
        risks = "|".join(sorted(_RISK_LEVELS))
        prompt = f"""Prepare draft product-category discussion points for the licensed advisor to review.

Advisor-confirmed client profile (the ONLY facts you may rely on):
{attributes}

Return JSON in exactly this structure:
{{
    "investment_recommendations": [
        {{
            "type": "{types}",
            "recommendation": "general category-level discussion point (no specific securities, funds or tickers)",
            "rationale": "how the confirmed attributes support this category",
            "profile_attributes_used": ["risk_tolerance|investment_objective|time_horizon|liquidity_needs|investment_experience"],
            "risk_level": "{risks}",
            "priority": "high|medium|low",
            "confidence": <float 0.0-1.0, your own uncalibrated estimate>,
            "implementation_steps": ["step"],
            "expected_outcome": "what the advisor would aim to achieve (no return figures)",
            "disclosure_required": true,
            "compliance_notes": ["disclosure or suitability note for the reviewer"]
        }}
    ],
    "compliance_considerations": ["suitability, disclosure or regulatory note for the reviewer"],
    "summary": "2-3 sentences describing the draft for the advisor"
}}

RULES:
1. Use only the confirmed attributes above. Every item must list the attributes it relies on in profile_attributes_used.
2. Do not assume, infer or invent anything else about the client (age, income, holdings, goals, emotions, readiness).
3. Do not name specific securities, funds, issuers or tickers. Do not state expected returns, probabilities or guarantees.
4. If the confirmed attributes do not support a recommendation, return an empty investment_recommendations list and say why in compliance_considerations.
5. Include a balanced view of benefits and risks for every item and mark disclosure_required accurately."""
        return await self._require_llm().run_json(
            self._agent("products", ModelRole.SPECIALIST, _PRODUCT_SYSTEM), prompt, purpose="recommendation_products"
        )

    async def _guidance_call(self, segments: List[RedactedSegment]) -> Dict[str, Any]:
        """Education / next actions from redacted text only: no profile, no sentiment, no product output."""
        fitted, truncated = fit_segments(segments, _MAX_EXCERPT_CHARS)
        excerpt = join_segments(fitted)
        note = "\n(The middle of a long conversation was omitted to fit.)" if truncated else ""
        prompt = f"""Prepare advisor-facing preparation notes from this redacted advisor-client conversation.
{wrap_transcript(excerpt)}{note}

Return JSON in exactly this structure:
{{
    "key_insights": ["insight about what the client wants to understand or decide"],
    "education_recommendations": [
        {{"topic": "topic to explain", "resource_type": "article|video|tool|meeting|course", "description": "what it covers", "priority": "high|medium|low", "estimated_time": "time to complete"}}
    ],
    "next_best_actions": [
        {{"action": "specific action for the advisor or client", "timeline": "immediate|this_week|this_month|next_meeting", "responsible": "advisor|client|both", "expected_outcome": "what it achieves"}}
    ],
    "conversation_guidance": {{
        "suggested_topics": ["topic"],
        "questions_to_explore": ["question"],
        "concerns_to_address": ["concern"]
    }},
    "summary": "2-3 sentences"
}}

RULES: Do not recommend products, assess risk tolerance or suitability, or infer facts about the client that were not stated. Base everything strictly on the conversation."""
        return await self._require_llm().run_json(
            self._agent("guidance", ModelRole.SPECIALIST, _GUIDANCE_SYSTEM), prompt, purpose="recommendation_guidance"
        )

    # ------------------------------------------------------------------------------------------ helpers
    @staticmethod
    def _segments(context: Union[RedactedText, Sequence[RedactedSegment], None]) -> List[RedactedSegment]:
        if context is None:
            return []
        if isinstance(context, RedactedText):
            return [RedactedSegment(text=require_redacted(context, "recommendation context"))] if context.text else []
        return [segment for segment in require_redacted_segments(context, "recommendation context") if segment.text.text]

    def _metadata(self, session_id: Optional[str], segments: List[RedactedSegment], *, profile_confirmed: bool) -> Dict[str, Any]:
        return {
            "session_id": session_id,
            "generated_at": utc_now_iso(),
            "agent": self.name,
            "selection_basis": "confirmed_client_profile",
            "profile_confirmed": profile_confirmed,
            "uses_sentiment_or_readiness": False,
            "ai_generated": True,
            "human_review_required": True,
            "confidence_note": "Model-stated and uncalibrated; not a measured accuracy or performance figure.",
            "conversation_segments_used": len(segments),
        }

    def _abstention(
        self, session_id: Optional[str], profile: Optional[ConfirmedClientProfile], segments: List[RedactedSegment]
    ) -> Dict[str, Any]:
        """Deterministic result for a missing/unconfirmed/incomplete profile. No model is called."""
        if profile is None:
            reason = "profile_missing"
            missing = [*REQUIRED_PROFILE_FIELDS, "confirmation"]
        else:
            missing = profile.missing_facts()
            reason = "profile_unconfirmed" if missing == ["confirmation"] else "profile_incomplete"
        readable = ", ".join(name.replace("_", " ") for name in missing)
        logger.info("recommendations.abstained", session_id=session_id, reason=reason, missing=len(missing))
        return {
            "status": STATUS_ABSTAINED,
            "abstention_reason": reason,
            "missing_facts": missing,
            "release_status": self._release_status(),
            "released_to_client": False,
            "human_review_required": True,
            "selection_basis": "confirmed_client_profile",
            "overall_assessment": {"key_insights": []},
            "investment_recommendations": [],
            "education_recommendations": [],
            "next_best_actions": [
                {
                    "action": f"Confirm the client's structured profile with the client before recommendations are prepared (needed: {readable})",
                    "timeline": "immediate",
                    "responsible": "advisor",
                    "expected_outcome": "Recommendations are drafted only from facts the advisor has confirmed",
                }
            ],
            "conversation_guidance": {"suggested_topics": [], "questions_to_explore": [], "concerns_to_address": []},
            "compliance_considerations": [
                "No recommendation was prepared: the confirmed profile is missing or incomplete. "
                "Sentiment, readiness and tone are never used in place of profile facts."
            ],
            "summary": "No product recommendations were prepared because the client's structured profile is not fully confirmed.",
            "metadata": self._metadata(session_id, segments, profile_confirmed=bool(profile and profile.confirmed)),
        }

    async def prioritize_recommendations(self, recommendations: List[Dict[str, Any]], max_count: int = 5) -> List[Dict[str, Any]]:
        """Order recommendation items by priority then stated confidence (pure sort; no suitability logic)."""
        items = [as_dict(item) for item in as_list(recommendations) if isinstance(item, dict)]
        return _sorted_by_priority(items)[: max(0, int(max_count))]

    def get_capabilities(self) -> Dict[str, Any]:
        """Capability description for the planner / API (no secrets)."""
        return {
            "agent_name": self.name,
            "description": self.description,
            "capabilities": self.capabilities,
            "product_categories": list(PRODUCT_TYPES),
            "required_profile_attributes": list(REQUIRED_PROFILE_FIELDS),
            "output_formats": ["json"],
            "specialized_features": ["profile_bound_selection", "missing_fact_abstention", "draft_pending_approval"],
            "limitations": [
                "selection is bound solely to the advisor-confirmed structured profile; sentiment/readiness are never used",
                "output is a draft for the advisor: never released to the client by this app (durable approval is a later phase)",
                "category-level only: no specific securities, return figures or guarantees",
            ],
        }


__all__ = [
    "InvestmentRecommendationAgent",
    "PRODUCT_TYPES",
    "RELEASE_ADVISOR_REVIEW_ONLY",
    "RELEASE_DRAFT_PENDING_APPROVAL",
    "STATUS_ABSTAINED",
    "STATUS_DRAFT",
]
