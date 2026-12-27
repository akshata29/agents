"""Investment summarization agent (GA Microsoft Agent Framework, P02-T04).

Persona-based session summaries and action-item extraction over **redacted** transcript segments only
(:class:`~app.privacy.redacted.RedactedSegment`; a plain ``str`` / raw dict raises ``RawTextRejected`` before any model
call). Output contracts are preserved, with these deliberate privacy/RAI changes:

* ``risk_tolerance_assessment`` (a model-inferred risk tolerance) is replaced by ``risk_tolerance_discussion``: what was
  *said* about risk, never an assessment. The advisor-confirmed structured profile is the only source of risk tolerance.
* Sentiment is optional advisor-coaching context; it is never used to assess suitability.
* AI-drafted recommendations are only included when explicitly marked ``release_status == "approved"``. Until the
  durable approval workflow exists (P03) nothing is approved, so drafts never flow into a summary.
* Every summary is labelled ``ai_generated`` / ``human_review_required``; ``client_summary`` is a *draft for the advisor*.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional, Sequence

import structlog
from accelerator_common.foundry import ModelRole

from ..llm import JSON_OBJECT_FORMAT, AdvisorLLM
from ..privacy.redacted import RedactedSegment, join_segments, require_redacted_segments
from .common import (
    REDACTION_NOTICE,
    as_dict,
    as_list,
    clamp,
    enum_or,
    fit_segments,
    sanitize_context,
    short_str,
    utc_now_iso,
    wrap_transcript,
)

logger = structlog.get_logger(__name__)

SUMMARY_TYPES = ["brief", "detailed", "comprehensive"]
PERSONAS = ["advisor", "compliance", "client", "general"]
_RESPONSIBLE = {"advisor", "client", "both"}
_PRIORITY = {"high", "medium", "low"}
_STATUS = {"accepted", "considering", "declined", "deferred"}
_TRAJECTORY = {"improving", "declining", "stable"}
_MAX_TRANSCRIPT_CHARS = 150_000
_LIST_LIMIT = 20

_PERSONA_SYSTEM = {
    "advisor": (
        "You are an AI assistant helping financial advisors summarize client meetings. Focus on actionable insights, "
        "follow-ups, and advisor-relevant details. Include both strategic and tactical information. Highlight areas "
        "requiring attention or follow-up."
    ),
    "compliance": (
        "You are an AI assistant helping compliance officers review advisor-client interactions. Focus on regulatory "
        "compliance, suitability discussions, disclosures, and conduct. Highlight potential compliance concerns or "
        "required documentation for a human reviewer; you do not make compliance determinations."
    ),
    "client": (
        "You are an AI assistant drafting client-friendly meeting summaries for the advisor to review. Use clear, "
        "jargon-free language. Focus on what the client needs to know and do. Make action items and next steps clear."
    ),
    "general": (
        "You are an AI assistant creating balanced, comprehensive meeting summaries. Provide objective, factual "
        "summaries suitable for general documentation. Include all relevant details without bias toward any audience."
    ),
}

_PERSONA_GUIDANCE = {
    "advisor": """
ADVISOR FOCUS:
- What does the advisor need to do next?
- What client concerns need addressing?
- What opportunities were identified?
- What research or preparation is needed?
- What products/strategies to explore further?
- Client relationship insights
""",
    "compliance": """
COMPLIANCE FOCUS:
- Were all disclosures properly made?
- Were the client's stated objectives, risk preferences and constraints discussed before any product was mentioned?
- Were any high-risk products discussed with appropriate context?
- Are there any pressure tactics or concerning language?
- Is documentation complete?
- Are there any regulatory red flags for human review?
""",
    "client": """
CLIENT FOCUS:
- What did we agree on?
- What am I supposed to do next?
- What is my advisor doing for me?
- What should I expect?
- Keep it simple and actionable
- No financial jargon
""",
    "general": """
GENERAL FOCUS:
- Comprehensive but balanced
- All stakeholders' perspectives
- Complete documentation
- Objective tone
""",
}

_DETAIL_GUIDANCE = {
    "brief": "Provide a concise 2-3 paragraph summary focusing on the most critical points.",
    "detailed": "Provide a comprehensive summary covering all important aspects of the conversation.",
    "comprehensive": (
        "Provide an exhaustive summary with detailed coverage of all discussion points, decisions, and nuances."
    ),
}

_ACTION_SYSTEM = (
    "You are an AI assistant specialized in extracting actionable tasks from conversations. "
    f"{REDACTION_NOTICE} Respond with a single JSON object and nothing else."
)


def _strings(value: Any, limit: int = _LIST_LIMIT, size: int = 400) -> List[str]:
    return [short_str(item, size) for item in as_list(value)[:limit] if isinstance(item, (str, int, float))]


def _records(value: Any, fields: Dict[str, int], limit: int = _LIST_LIMIT) -> List[Dict[str, Any]]:
    """Normalise a list of records to known string fields (plain strings become the first field)."""
    first = next(iter(fields))
    records: List[Dict[str, Any]] = []
    for item in as_list(value)[:limit]:
        if isinstance(item, str):
            records.append({first: short_str(item, fields[first])})
        elif isinstance(item, dict):
            record = {key: short_str(item.get(key), size) for key, size in fields.items() if item.get(key) not in (None, "")}
            if record:
                records.append(record)
    return records


def _action_items(value: Any) -> List[Dict[str, Any]]:
    items = []
    for item in as_list(value)[:_LIST_LIMIT]:
        item = {"action": item} if isinstance(item, str) else as_dict(item)
        action = short_str(item.get("action"), 500)
        if not action:
            continue
        entry: Dict[str, Any] = {"action": action}
        if item.get("responsible"):
            entry["responsible"] = enum_or(item.get("responsible"), _RESPONSIBLE, "both")
        if item.get("priority"):
            entry["priority"] = enum_or(item.get("priority"), _PRIORITY, "medium")
        for key, size in (("deadline", 120), ("details", 500), ("context", 500), ("success_criteria", 300)):
            if item.get(key):
                entry[key] = short_str(item.get(key), size)
        dependencies = _strings(item.get("dependencies"), 10, 200)
        if dependencies:
            entry["dependencies"] = dependencies
        items.append(entry)
    return items


def _topics(value: Any) -> List[Dict[str, Any]]:
    topics: List[Dict[str, Any]] = []
    for item in as_list(value)[:_LIST_LIMIT]:
        if isinstance(item, str):
            topics.append({"topic": short_str(item, 200), "summary": "", "key_insights": []})
        elif isinstance(item, dict) and (item.get("topic") or item.get("summary")):
            topics.append(
                {
                    "topic": short_str(item.get("topic"), 200),
                    "summary": short_str(item.get("summary"), 800),
                    "key_insights": _strings(item.get("key_insights"), 8, 300),
                }
            )
    return topics


def _reviewed(value: Any) -> List[Dict[str, Any]]:
    reviewed: List[Dict[str, Any]] = []
    for item in as_list(value)[:_LIST_LIMIT]:
        if isinstance(item, str):
            reviewed.append({"recommendation": short_str(item, 500)})
        elif isinstance(item, dict) and item.get("recommendation"):
            entry = {
                "recommendation": short_str(item.get("recommendation"), 500),
                "client_response": short_str(item.get("client_response"), 500),
                "next_steps": short_str(item.get("next_steps"), 500),
            }
            if item.get("status"):
                entry["status"] = enum_or(item.get("status"), _STATUS, "considering")
            reviewed.append(entry)
    return reviewed


def _normalise_summary(raw: Dict[str, Any]) -> Dict[str, Any]:
    progression = as_dict(raw.get("sentiment_progression"))
    discussion = as_dict(raw.get("risk_tolerance_discussion"))
    analytics = as_dict(raw.get("analytics_summary"))
    readiness = as_dict(raw.get("investment_readiness"))
    return {
        "summary": short_str(raw.get("summary"), 6000),
        "key_points": _strings(raw.get("key_points")),
        "action_items": _action_items(raw.get("action_items")),
        "decisions_made": _records(
            raw.get("decisions_made"), {"decision": 500, "rationale": 500, "impact": 500}
        ),
        "client_commitments": _records(
            raw.get("client_commitments"), {"commitment": 500, "timeline": 200, "notes": 500}
        ),
        "topics_discussed": _topics(raw.get("topics_discussed")),
        "recommendations_reviewed": _reviewed(raw.get("recommendations_reviewed")),
        "sentiment_progression": {
            "initial_state": short_str(progression.get("initial_state"), 300),
            "final_state": short_str(progression.get("final_state"), 300),
            "key_shifts": _strings(progression.get("key_shifts"), 10, 300),
            "overall_trajectory": enum_or(progression.get("overall_trajectory"), _TRAJECTORY, "stable"),
            "investment_readiness_score": clamp(progression.get("investment_readiness_score"), 0.0, 1.0),
            "dominant_emotions": _strings(progression.get("dominant_emotions"), 6, 60),
        },
        "risk_tolerance_discussion": {
            "client_statements": _strings(discussion.get("client_statements"), 10, 400),
            "follow_up_questions": _strings(discussion.get("follow_up_questions"), 10, 300),
            "note": "Not an assessment. Risk tolerance is taken only from the advisor-confirmed structured profile.",
        },
        "analytics_summary": {
            key: short_str(analytics.get(key), 600)
            for key in (
                "sentiment_insights",
                "recommendation_alignment",
                "emotional_indicators",
                "readiness_factors",
            )
        },
        "investment_readiness": {
            "current_level": short_str(readiness.get("current_level"), 400),
            "factors": _strings(readiness.get("factors"), 10, 300),
            "recommendations": _strings(readiness.get("recommendations"), 10, 300),
        },
        "follow_ups": _records(
            raw.get("follow_ups"),
            {"topic": 200, "purpose": 400, "suggested_timeline": 120, "preparation_needed": 400},
        ),
        "compliance_notes": _strings(raw.get("compliance_notes"), 15, 600),
        "advisor_notes": short_str(raw.get("advisor_notes"), 3000),
        "client_summary": short_str(raw.get("client_summary"), 3000),
        "next_meeting_agenda": _strings(raw.get("next_meeting_agenda"), 15, 300),
    }


def _approved_only(recommendations: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Recommendations reach a summary only when explicitly approved (P03 workflow); drafts never do."""
    if isinstance(recommendations, dict) and recommendations.get("release_status") == "approved":
        return recommendations
    return None


class InvestmentSummarizationAgent:
    """Persona-based summaries and action items over redacted segments."""

    def __init__(
        self,
        settings: Any,
        llm: AdvisorLLM,
        name: str = "investment_summarization",
        description: str = "Creates investment session summaries (redacted input only; human review required)",
    ) -> None:
        self.app_settings = settings
        self.name = name
        self.description = description
        self._llm = llm
        self._agents: Dict[str, Any] = {}
        self.summary_types = list(SUMMARY_TYPES)
        self.personas = list(PERSONAS)

    @property
    def capabilities(self) -> List[str]:
        return [
            "session_summarization",
            "action_item_extraction",
            "decision_tracking",
            "commitment_tracking",
            "persona_based_summaries",
            "follow_up_recommendations",
        ]

    def _agent(self, key: str, role: ModelRole, instructions: str) -> Any:
        if key not in self._agents:
            self._agents[key] = self._llm.build_agent(
                role, name=f"{self.name}_{key}", instructions=instructions, response_format=JSON_OBJECT_FORMAT
            )
        return self._agents[key]

    def _persona_system(self, persona: str) -> str:
        return f"{_PERSONA_SYSTEM.get(persona, _PERSONA_SYSTEM['general'])} {REDACTION_NOTICE} Respond with a single JSON object and nothing else."

    # ------------------------------------------------------------------------------------------- summary
    async def generate_session_summary(
        self,
        transcript_segments: Sequence[RedactedSegment],
        sentiment_data: Optional[Dict[str, Any]] = None,
        recommendations: Optional[Dict[str, Any]] = None,
        session_id: Optional[str] = None,
        summary_type: str = "detailed",
        persona: str = "advisor",
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Summarise redacted segments. ``context`` is accepted for compatibility and ignored."""
        segments = require_redacted_segments(transcript_segments)
        summary_type = enum_or(summary_type, set(SUMMARY_TYPES), "detailed")
        persona = enum_or(persona, set(PERSONAS), "general")
        fitted, truncated = fit_segments(segments, _MAX_TRANSCRIPT_CHARS)
        transcript = join_segments(fitted)
        approved = _approved_only(recommendations)
        logger.info(
            "summary.generate",
            session_id=session_id,
            segment_count=len(segments),
            summary_type=summary_type,
            persona=persona,
            has_sentiment=bool(sentiment_data),
            has_recommendations=bool(approved),
            truncated=truncated,
        )

        sentiment_section = ""
        if sentiment_data:
            sentiment_section = f"""

SENTIMENT ANALYSIS (advisor coaching context only; not a suitability or risk-tolerance assessment):
{json.dumps(sanitize_context(sentiment_data), indent=2, default=str)}

Use it only to describe the emotional journey and engagement. Do not infer risk tolerance or product suitability from it.
"""
        recommendations_section = ""
        if approved:
            recommendations_section = f"""

APPROVED RECOMMENDATIONS (released by a human reviewer):
{json.dumps(sanitize_context(approved), indent=2, default=str)}
"""
        truncated_note = (
            "\nNOTE: the middle of a very long transcript was omitted to fit the model context; say so in the summary.\n"
            if truncated
            else ""
        )
        prompt = f"""Generate a comprehensive summary of this investment advisor-client session.

CONVERSATION TRANSCRIPT ({len(segments)} segments, redacted):
{wrap_transcript(transcript)}
{truncated_note}{sentiment_section}{recommendations_section}

SUMMARY REQUIREMENTS:
- Summary Type: {summary_type}
- Target Persona: {persona}
- {_DETAIL_GUIDANCE[summary_type]}
- Do not assess the client's risk tolerance or suitability. Record only what was said about risk, objectives and constraints.
- AI-generated draft for human review: do not present anything as an approved recommendation or advice.

Provide the summary in this JSON structure (omit nothing; use empty lists or empty strings when there is no content):

{{
    "summary": "Main narrative summary of the session",
    "key_points": ["Key point"],
    "action_items": [
        {{"action": "Specific action", "responsible": "advisor|client|both", "deadline": "timeframe or date", "priority": "high|medium|low", "details": "Additional context"}}
    ],
    "decisions_made": [{{"decision": "What was decided", "rationale": "Why", "impact": "Expected impact"}}],
    "client_commitments": [{{"commitment": "What the client committed to", "timeline": "When", "notes": "Context"}}],
    "topics_discussed": [{{"topic": "Topic name", "summary": "Brief summary", "key_insights": ["insight"]}}],
    "recommendations_reviewed": [
        {{"recommendation": "Investment idea discussed in the conversation", "client_response": "How the client responded", "status": "accepted|considering|declined|deferred", "next_steps": "What happens next"}}
    ],
    "sentiment_progression": {{
        "initial_state": "Client's emotional state at start",
        "final_state": "Client's emotional state at end",
        "key_shifts": ["Notable changes in sentiment or engagement"],
        "overall_trajectory": "improving|declining|stable",
        "investment_readiness_score": <number 0.0-1.0 or null>,
        "dominant_emotions": ["Top emotions observed"]
    }},
    "risk_tolerance_discussion": {{
        "client_statements": ["What the client said about risk, loss or volatility (paraphrase; this is not an assessment)"],
        "follow_up_questions": ["Questions the advisor should ask to confirm the structured profile"]
    }},
    "analytics_summary": {{
        "sentiment_insights": "How the tone informed understanding of the conversation",
        "recommendation_alignment": "Only if approved recommendations were provided; otherwise empty",
        "emotional_indicators": "Key emotional states that influenced the conversation",
        "readiness_factors": "What contributed to or hindered readiness to decide"
    }},
    "investment_readiness": {{"current_level": "Description of readiness to engage", "factors": ["factor"], "recommendations": ["Steps to help"]}},
    "follow_ups": [{{"topic": "Follow-up topic", "purpose": "Why", "suggested_timeline": "When", "preparation_needed": "What to prepare"}}],
    "compliance_notes": ["Compliance-relevant observations, disclosures made, or concerns for human review"],
    "advisor_notes": "Private notes for the advisor (not for the client)",
    "client_summary": "Simplified draft the advisor may review before sharing; no scores, no sentiment labels",
    "next_meeting_agenda": ["Suggested topic"]
}}

PERSONA-SPECIFIC GUIDANCE:
{_PERSONA_GUIDANCE[persona]}
Be thorough, accurate and professional. Base all content strictly on the conversation text."""
        raw = await self._llm.run_json(
            self._agent(f"summary_{persona}", ModelRole.SYNTHESIZER, self._persona_system(persona)),
            prompt,
            purpose=f"summary_{persona}",
        )
        result = _normalise_summary(raw)
        result["metadata"] = {
            "session_id": session_id,
            "generated_at": utc_now_iso(),
            "summary_type": summary_type,
            "persona": persona,
            "segment_count": len(segments),
            "has_sentiment_data": bool(sentiment_data),
            "has_recommendations": bool(approved),
            "transcript_truncated": truncated,
            "ai_generated": True,
            "human_review_required": True,
            "not_a_suitability_assessment": True,
            "agent": self.name,
        }
        logger.info(
            "summary.completed",
            key_points=len(result["key_points"]),
            action_items=len(result["action_items"]),
            decisions=len(result["decisions_made"]),
        )
        return result

    async def generate_persona_summaries(
        self,
        transcript_segments: Sequence[RedactedSegment],
        sentiment_data: Optional[Dict[str, Any]] = None,
        recommendations: Optional[Dict[str, Any]] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Summaries for every persona, generated in parallel: ``{advisor, compliance, client, general}``."""
        segments = require_redacted_segments(transcript_segments)
        logger.info("summary.multi_persona", session_id=session_id, personas=len(self.personas))
        results = await asyncio.gather(
            *(
                self.generate_session_summary(
                    segments,
                    sentiment_data=sentiment_data,
                    recommendations=recommendations,
                    session_id=session_id,
                    summary_type="detailed",
                    persona=persona,
                )
                for persona in self.personas
            )
        )
        return dict(zip(self.personas, results))

    # ------------------------------------------------------------------------------------------ actions
    async def extract_action_items(self, transcript_segments: Sequence[RedactedSegment]) -> List[Dict[str, Any]]:
        """Concrete, owned action items from redacted segments."""
        segments = require_redacted_segments(transcript_segments)
        fitted, truncated = fit_segments(segments, _MAX_TRANSCRIPT_CHARS)
        transcript = join_segments(fitted)
        logger.info("summary.action_items", segment_count=len(segments), truncated=truncated)
        prompt = f"""Analyze this investment advisor-client conversation (redacted) and extract all action items.

{wrap_transcript(transcript)}

Return JSON:
{{
    "action_items": [
        {{
            "action": "Specific, actionable task",
            "responsible": "advisor|client|both",
            "deadline": "Timeframe or date, if stated",
            "priority": "high|medium|low",
            "context": "Why this action is needed",
            "dependencies": ["Any prerequisites"],
            "success_criteria": "How to know it is done"
        }}
    ]
}}

GUIDELINES:
- Only include concrete, actionable items stated or clearly implied in the conversation (not vague intentions)
- Assign responsibility only when it is clear from the text
- Do not invent deadlines; leave the field out when none was stated"""
        raw = await self._llm.run_json(
            self._agent("actions", ModelRole.SPECIALIST, _ACTION_SYSTEM), prompt, purpose="summary_action_items"
        )
        items = _action_items(raw.get("action_items"))
        logger.info("summary.action_items_extracted", count=len(items))
        return items

    def get_capabilities(self) -> Dict[str, Any]:
        """Capability description for the planner / API (no secrets)."""
        return {
            "agent_name": self.name,
            "description": self.description,
            "capabilities": self.capabilities,
            "summary_types": self.summary_types,
            "personas": self.personas,
            "output_formats": ["json"],
            "specialized_features": [
                "persona_based_summaries",
                "action_item_extraction",
                "decision_tracking",
                "sentiment_integration",
            ],
            "limitations": [
                "AI-generated drafts; human review required",
                "never assesses risk tolerance or suitability",
                "only approved recommendations are ever included",
            ],
        }


__all__ = ["InvestmentSummarizationAgent", "PERSONAS", "SUMMARY_TYPES"]
