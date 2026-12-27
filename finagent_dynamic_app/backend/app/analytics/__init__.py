"""Deterministic financial analytics for FinAgent (no LLM arithmetic)."""

from .scoring import (  # noqa: F401
    AltmanResult,
    PiotroskiResult,
    StatementPeriod,
    compute_altman,
    compute_piotroski,
    compute_ratios,
    periods_from_fmp,
    render_scorecard_markdown,
)

__all__ = [
    "AltmanResult",
    "PiotroskiResult",
    "StatementPeriod",
    "compute_altman",
    "compute_piotroski",
    "compute_ratios",
    "periods_from_fmp",
    "render_scorecard_markdown",
]
