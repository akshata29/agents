"""Deterministic Piotroski F-Score, Altman Z / Z'' and ratio computation (COND-RAI-04).

Every figure the fundamentals agent presents is computed here, in Python, from the reported
statement line items. The LLM only *explains* the pre-computed, source-attributed result; it never
does arithmetic and never classifies risk zones.

Published model definitions used (no invented constants):

* Piotroski (2000) F-Score: nine binary signals (profitability 1-4, leverage/liquidity/dilution 5-7,
  operating efficiency 8-9). Requires the current and the prior fiscal year.
* Altman (1968) Z for public manufacturers: ``1.2*X1 + 1.4*X2 + 3.3*X3 + 0.6*X4 + 1.0*X5`` with
  zones ``> 2.99`` safe, ``1.81-2.99`` grey, ``< 1.81`` distress.
* Altman (1995) Z'' for non-manufacturers / emerging-market issuers:
  ``6.56*X1 + 3.26*X2 + 6.72*X3 + 1.05*X4`` with zones ``> 2.60`` safe, ``1.10-2.60`` grey,
  ``< 1.10`` distress.
* Altman Z is *not* econometrically valid for financial institutions and REITs: it is suppressed
  with an explicit caveat for those sectors.

The model is not selected unless the caller supplies an explicit manufacturer classification or a
valid SIC code. SIC 2000-3999 denotes manufacturing; unknown classifications abstain.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence

ALTMAN_SUPPRESSED_SECTORS = frozenset({"financials", "financial", "financial services", "real estate"})
ALTMAN_SUPPRESSED_INDUSTRIES = frozenset(
    {
        "asset management",
        "banks",
        "banks diversified",
        "banks regional",
        "capital markets",
        "insurance brokers",
        "insurance diversified",
        "insurance life",
        "insurance property and casualty",
        "insurance reinsurance",
        "reit diversified",
        "reit healthcare facilities",
        "reit mortgage",
        "reit residential",
        "reit retail",
        "reit specialty",
    }
)

ALTMAN_ZPP_SAFE, ALTMAN_ZPP_DISTRESS = 2.60, 1.10
ALTMAN_Z_SAFE, ALTMAN_Z_DISTRESS = 2.99, 1.81


@dataclass
class StatementPeriod:
    """Reported line items for one fiscal period (reporting-currency units)."""

    period: str
    revenue: Optional[float] = None
    gross_profit: Optional[float] = None
    net_income: Optional[float] = None
    operating_income: Optional[float] = None  # EBIT proxy
    operating_cash_flow: Optional[float] = None
    total_assets: Optional[float] = None
    total_liabilities: Optional[float] = None
    current_assets: Optional[float] = None
    current_liabilities: Optional[float] = None
    long_term_debt: Optional[float] = None
    retained_earnings: Optional[float] = None
    total_equity: Optional[float] = None
    shares_outstanding: Optional[float] = None
    market_cap: Optional[float] = None


@dataclass
class PiotroskiResult:
    status: str  # computed | insufficient_data
    score: Optional[int] = None
    signals: Dict[str, Optional[bool]] = field(default_factory=dict)
    missing: List[str] = field(default_factory=list)
    periods: Optional[tuple] = None

    def band(self) -> Optional[str]:
        if self.score is None:
            return None
        return "low (0-3)" if self.score <= 3 else "mid (4-6)" if self.score <= 6 else "high (7-9)"


@dataclass
class AltmanResult:
    status: str  # computed | suppressed | insufficient_data
    model: Optional[str] = None  # "Z''" | "Z"
    value: Optional[float] = None
    zone: Optional[str] = None  # safe | grey | distress
    components: Dict[str, float] = field(default_factory=dict)
    caveat: Optional[str] = None
    missing: List[str] = field(default_factory=list)
    period: Optional[str] = None


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _div(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or b == 0:
        return None
    return a / b


def periods_from_fmp(
    income: Optional[Sequence[Mapping[str, Any]]],
    balance: Optional[Sequence[Mapping[str, Any]]],
    cash_flow: Optional[Sequence[Mapping[str, Any]]],
    *,
    market_cap: Optional[float] = None,
) -> List[StatementPeriod]:
    """Join FMP income/balance/cash-flow rows by ``date`` (newest first). Missing items stay ``None``."""
    by_date: Dict[str, Dict[str, Mapping[str, Any]]] = {}
    for key, rows in (("i", income), ("b", balance), ("c", cash_flow)):
        for row in rows or []:
            if isinstance(row, Mapping) and row.get("date"):
                by_date.setdefault(str(row["date"]), {})[key] = row
    out: List[StatementPeriod] = []
    for date in sorted(by_date, reverse=True):
        i, b, c = by_date[date].get("i", {}), by_date[date].get("b", {}), by_date[date].get("c", {})
        out.append(
            StatementPeriod(
                period=date,
                revenue=_num(i.get("revenue")),
                gross_profit=_num(i.get("grossProfit")),
                net_income=_num(i.get("netIncome")),
                operating_income=_num(i.get("operatingIncome")),
                operating_cash_flow=_num(c.get("netCashProvidedByOperatingActivities")),
                total_assets=_num(b.get("totalAssets")),
                total_liabilities=_num(b.get("totalLiabilities")),
                current_assets=_num(b.get("totalCurrentAssets")),
                current_liabilities=_num(b.get("totalCurrentLiabilities")),
                long_term_debt=_num(b.get("longTermDebt")),
                retained_earnings=_num(b.get("retainedEarnings")),
                total_equity=_num(b.get("totalStockholdersEquity")),
                shares_outstanding=_num(i.get("weightedAverageShsOut")),
                market_cap=market_cap if not out else None,  # market cap is as-of now: latest only
            )
        )
    return out


def compute_ratios(p: StatementPeriod) -> Dict[str, Optional[float]]:
    """Plain ratios for one period; ``None`` when an input is missing or a denominator is zero."""
    return {
        "gross_margin": _div(p.gross_profit, p.revenue),
        "net_margin": _div(p.net_income, p.revenue),
        "roa": _div(p.net_income, p.total_assets),
        "roe": _div(p.net_income, p.total_equity),
        "current_ratio": _div(p.current_assets, p.current_liabilities),
        "debt_to_equity": _div(p.total_liabilities, p.total_equity),
        "asset_turnover": _div(p.revenue, p.total_assets),
    }


def _gt(a: Optional[float], b: Optional[float]) -> Optional[bool]:
    return None if a is None or b is None else a > b


def compute_piotroski(current: StatementPeriod, prior: StatementPeriod) -> PiotroskiResult:
    """Nine-signal Piotroski score. Any signal with missing inputs makes the score unavailable."""
    cr, pr = compute_ratios(current), compute_ratios(prior)
    lev_c = _div(current.long_term_debt, current.total_assets)
    lev_p = _div(prior.long_term_debt, prior.total_assets)
    cfo = current.operating_cash_flow
    signals: Dict[str, Optional[bool]] = {
        "F1_roa_positive": None if cr["roa"] is None else cr["roa"] > 0,
        "F2_cfo_positive": None if cfo is None else cfo > 0,
        "F3_roa_improving": _gt(cr["roa"], pr["roa"]),
        "F4_cfo_exceeds_net_income": _gt(cfo, current.net_income),
        "F5_leverage_falling": _gt(lev_p, lev_c),
        "F6_current_ratio_improving": _gt(cr["current_ratio"], pr["current_ratio"]),
        "F7_no_dilution": (
            None
            if current.shares_outstanding is None or prior.shares_outstanding is None
            else current.shares_outstanding <= prior.shares_outstanding
        ),
        "F8_gross_margin_improving": _gt(cr["gross_margin"], pr["gross_margin"]),
        "F9_asset_turnover_improving": _gt(cr["asset_turnover"], pr["asset_turnover"]),
    }
    missing = [k for k, v in signals.items() if v is None]
    periods = (current.period, prior.period)
    if missing:
        return PiotroskiResult("insufficient_data", None, signals, missing, periods)
    return PiotroskiResult("computed", sum(1 for v in signals.values() if v), signals, [], periods)


def _is_suppressed(sector: Optional[str], industry: Optional[str]) -> bool:
    if sector and sector.strip().lower() in ALTMAN_SUPPRESSED_SECTORS:
        return True
    ind = " ".join((industry or "").strip().lower().replace("&", "and").replace("-", " ").split())
    return ind in ALTMAN_SUPPRESSED_INDUSTRIES


def _manufacturer_status(is_manufacturer: Optional[bool], sic_code: Any) -> Optional[bool]:
    if is_manufacturer is not None:
        return is_manufacturer
    code = _num(sic_code)
    if code is None or not code.is_integer():
        return None
    return 2000 <= int(code) <= 3999


def compute_altman(
    p: StatementPeriod,
    *,
    sector: Optional[str] = None,
    industry: Optional[str] = None,
    is_manufacturer: Optional[bool] = None,
    sic_code: Any = None,
) -> AltmanResult:
    """Sector-appropriate Altman model, suppressed (with caveat) for financials and REITs."""
    if _is_suppressed(sector, industry):
        return AltmanResult(
            status="suppressed",
            caveat=(
                "Altman Z is not econometrically valid for financial institutions and REITs "
                f"(sector: {sector or 'n/a'}; industry: {industry or 'n/a'}); no distress zone is reported."
            ),
            period=p.period,
        )
    manufacturer = _manufacturer_status(is_manufacturer, sic_code)
    if manufacturer is None:
        return AltmanResult(
            status="insufficient_data",
            missing=["verified manufacturer classification (explicit flag or SIC code)"],
            period=p.period,
        )
    wc = None if p.current_assets is None or p.current_liabilities is None else p.current_assets - p.current_liabilities
    x1 = _div(wc, p.total_assets)
    x2 = _div(p.retained_earnings, p.total_assets)
    x3 = _div(p.operating_income, p.total_assets)
    if manufacturer:
        parts = {
            "X1": x1,
            "X2": x2,
            "X3": x3,
            "X4": _div(p.market_cap, p.total_liabilities),
            "X5": _div(p.revenue, p.total_assets),
        }
        missing = [k for k, v in parts.items() if v is None]
        if missing:
            return AltmanResult("insufficient_data", "Z", missing=missing, period=p.period)
        z = 1.2 * parts["X1"] + 1.4 * parts["X2"] + 3.3 * parts["X3"] + 0.6 * parts["X4"] + 1.0 * parts["X5"]
        zone = "safe" if z > ALTMAN_Z_SAFE else "distress" if z < ALTMAN_Z_DISTRESS else "grey"
        return AltmanResult("computed", "Z", round(z, 4), zone, {k: round(v, 6) for k, v in parts.items()}, period=p.period)
    parts = {"X1": x1, "X2": x2, "X3": x3, "X4": _div(p.total_equity, p.total_liabilities)}
    missing = [k for k, v in parts.items() if v is None]
    if missing:
        return AltmanResult("insufficient_data", "Z''", missing=missing, period=p.period)
    z2 = 6.56 * parts["X1"] + 3.26 * parts["X2"] + 6.72 * parts["X3"] + 1.05 * parts["X4"]
    zone = "safe" if z2 > ALTMAN_ZPP_SAFE else "distress" if z2 < ALTMAN_ZPP_DISTRESS else "grey"
    return AltmanResult("computed", "Z''", round(z2, 4), zone, {k: round(v, 6) for k, v in parts.items()}, period=p.period)


def _fmt(v: Optional[float], pct: bool = False) -> str:
    if v is None:
        return "n/a"
    return f"{v * 100:.1f}%" if pct else f"{v:.2f}"


def render_scorecard_markdown(
    ticker: str,
    periods: Sequence[StatementPeriod],
    *,
    sector: Optional[str] = None,
    industry: Optional[str] = None,
    is_manufacturer: Optional[bool] = None,
    sic_code: Any = None,
    source: str = "Financial Modeling Prep statements",
) -> str:
    """Source-attributed, pre-computed scorecard that is handed to the LLM verbatim."""
    if not periods:
        return f"No statement data was returned for {ticker}; no ratios or scores were computed."
    lines = [f"### Deterministic scorecard for {ticker} (computed in Python from {source}; not LLM-derived)", ""]
    lines.append("| Period | Gross margin | Net margin | ROA | ROE | Current ratio | Liabilities/Equity | Asset turnover |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for p in periods[:5]:
        r = compute_ratios(p)
        lines.append(
            f"| {p.period} | {_fmt(r['gross_margin'], True)} | {_fmt(r['net_margin'], True)} | {_fmt(r['roa'], True)} "
            f"| {_fmt(r['roe'], True)} | {_fmt(r['current_ratio'])} | {_fmt(r['debt_to_equity'])} | {_fmt(r['asset_turnover'])} |"
        )
    lines.append("")
    if len(periods) >= 2:
        pio = compute_piotroski(periods[0], periods[1])
        if pio.status == "computed":
            lines.append(f"Piotroski F-Score ({pio.periods[0]} vs {pio.periods[1]}): **{pio.score}/9** ({pio.band()}).")
            lines.append("Signals: " + ", ".join(f"{k}={'1' if v else '0'}" for k, v in pio.signals.items()))
        else:
            lines.append(f"Piotroski F-Score: unavailable (missing inputs for {', '.join(pio.missing)}).")
    else:
        lines.append("Piotroski F-Score: unavailable (two fiscal periods are required).")
    alt = compute_altman(
        periods[0],
        sector=sector,
        industry=industry,
        is_manufacturer=is_manufacturer,
        sic_code=sic_code,
    )
    if alt.status == "computed":
        lines.append(
            f"Altman {alt.model}-Score ({alt.period}): **{alt.value}** ({alt.zone} zone; components "
            + ", ".join(f"{k}={v}" for k, v in alt.components.items())
            + ")."
        )
        if alt.model == "Z''":
            lines.append("Model note: Z'' (non-manufacturer) thresholds apply: >2.60 safe, 1.10-2.60 grey, <1.10 distress.")
    elif alt.status == "suppressed":
        lines.append(f"Altman Z: **suppressed.** {alt.caveat}")
    else:
        lines.append("Altman score: unavailable (missing " + ", ".join(alt.missing) + ").")
    return "\n".join(lines)
