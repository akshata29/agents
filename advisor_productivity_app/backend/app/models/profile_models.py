"""Advisor-confirmed structured client profile (P02-T04, COND-RAI-02 / COND-RAI-06).

Product / recommendation *selection* in this app is bound **solely** to these explicit, advisor-confirmed,
structured attributes. They are never inferred from sentiment, "readiness", emotion, tone or any other signal in
the conversation, and nothing here is a suitability rule: the model only receives the confirmed values and is
instructed to abstain when a required attribute is missing.

The attribute names follow the customer-specific suitability factors used in US broker-dealer regulation
(FINRA Rule 2111 / Regulation Best Interest): risk tolerance, investment objective, time horizon, liquidity needs
and investment experience. The closed value vocabularies below are *input choices for the advisor* so that no
free text (and therefore no names, account numbers or prompt injection) can enter the selection prompt; they are
not product-eligibility rules. Compliance owners may widen or rename the vocabularies; that is a policy change
tracked outside this code (no SME sign-off is claimed here).

``confirmed_by`` / ``confirmed_at`` are set **server-side** from the authenticated principal; a client cannot
supply them (``extra="forbid"`` rejects unknown fields and the service overwrites both).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

RiskTolerance = Literal["conservative", "moderately_conservative", "moderate", "moderately_aggressive", "aggressive"]
InvestmentObjective = Literal[
    "capital_preservation", "income", "balanced", "growth", "aggressive_growth"
]
TimeHorizon = Literal["under_3_years", "3_to_10_years", "over_10_years"]
LiquidityNeeds = Literal["low", "moderate", "high"]
InvestmentExperience = Literal["none", "limited", "moderate", "extensive"]

#: Attributes that must all be present (and ``confirmed``) before any product recommendation is attempted.
REQUIRED_PROFILE_FIELDS = (
    "risk_tolerance",
    "investment_objective",
    "time_horizon",
    "liquidity_needs",
    "investment_experience",
)


class ConfirmedClientProfile(BaseModel):
    """Structured profile attributes the advisor has explicitly confirmed for this session."""

    model_config = ConfigDict(extra="forbid")

    confirmed: bool = False
    risk_tolerance: Optional[RiskTolerance] = None
    investment_objective: Optional[InvestmentObjective] = None
    time_horizon: Optional[TimeHorizon] = None
    liquidity_needs: Optional[LiquidityNeeds] = None
    investment_experience: Optional[InvestmentExperience] = None
    # Server-set; any client-supplied value is overwritten by ``stamp``.
    confirmed_by: Optional[str] = Field(default=None, max_length=64)
    confirmed_at: Optional[datetime] = None

    def missing_facts(self) -> List[str]:
        """Names of the required attributes that are absent, plus ``confirmation`` when not confirmed."""
        missing = [name for name in REQUIRED_PROFILE_FIELDS if getattr(self, name) is None]
        if not self.confirmed:
            missing.append("confirmation")
        return missing

    @property
    def is_complete(self) -> bool:
        return not self.missing_facts()

    def stamp(self, principal_oid: str) -> "ConfirmedClientProfile":
        """Return a copy whose provenance fields are set by the server from the authenticated principal."""
        return self.model_copy(
            update={"confirmed_by": str(principal_oid)[:64], "confirmed_at": datetime.now(timezone.utc)}
        )

    def selection_attributes(self) -> Dict[str, str]:
        """The *only* data the recommendation prompt may use for selection (values, never free text)."""
        return {name: str(getattr(self, name)) for name in REQUIRED_PROFILE_FIELDS if getattr(self, name) is not None}


__all__ = [
    "ConfirmedClientProfile",
    "InvestmentExperience",
    "InvestmentObjective",
    "LiquidityNeeds",
    "REQUIRED_PROFILE_FIELDS",
    "RiskTolerance",
    "TimeHorizon",
]
