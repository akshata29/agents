"""Validation for reviewed market-data and SEC tool parameters."""

from __future__ import annotations

from typing import Any, Mapping

_PERIODS = frozenset({"1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"})
_INTERVALS = frozenset({"1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h", "1d", "5d", "1wk", "1mo", "3mo"})
_INTRADAY = frozenset({"1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h"})


def validate_tool_parameters(tool: str, parameters: Mapping[str, Any]) -> None:
    if "days" in parameters:
        days = parameters["days"]
        if isinstance(days, bool) or not isinstance(days, int) or days < 1:
            raise ValueError("The analysis horizon requires a positive integer days value")
    if tool == "get_financial_metrics":
        years = parameters.get("years", 4)
        if isinstance(years, bool) or not isinstance(years, int) or years < 1:
            raise ValueError("Financial metrics require a positive integer years value")
    elif tool == "get_historical_stock_prices":
        period = parameters.get("period", "1y")
        interval = parameters.get("interval", "1d")
        if period not in _PERIODS or interval not in _INTERVALS:
            raise ValueError("Unsupported historical-price period or interval")
        if interval in _INTRADAY and period not in {"1d", "5d", "1mo"}:
            raise ValueError("Intraday historical prices require a period within 60 days")
        if interval == "1m" and period not in {"1d", "5d"}:
            raise ValueError("One-minute historical prices require a period within seven days")
    elif tool == "get_recommendations":
        if parameters.get("recommendation_type", "recommendations") not in {
            "recommendations", "upgrades_downgrades"
        }:
            raise ValueError("Unsupported analyst recommendation type")
    elif tool in {"sec_filings", "form_10k", "form_10q"}:
        resolve_sec_report_type(tool, parameters)


def resolve_sec_report_type(tool: str, parameters: Mapping[str, Any]) -> str:
    expected = {"form_10k": "10-K", "form_10q": "10-Q"}.get(tool)
    requested = parameters.get("report_type")
    if requested is not None and requested not in {"10-K", "10-Q"}:
        raise ValueError("SEC filing type must be 10-K or 10-Q")
    if expected and requested is not None and requested != expected:
        raise ValueError("SEC filing type conflicts with the reviewed tool")
    report_type = expected or requested or "10-K"
    year = parameters.get("year", "latest")
    if year not in (None, "latest") and (not str(year).isdigit() or len(str(year)) != 4):
        raise ValueError("SEC filing year must be four digits or latest")
    quarter = parameters.get("quarter")
    if quarter is not None and (
        report_type != "10-Q" or str(quarter).upper().removeprefix("Q") not in {"1", "2", "3"}
    ):
        raise ValueError("A quarterly SEC filing requires Q1, Q2, or Q3")
    return report_type
