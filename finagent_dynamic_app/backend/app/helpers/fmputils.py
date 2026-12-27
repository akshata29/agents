"""Financial Modeling Prep's current stable financial-data API."""

from __future__ import annotations

import json
import math
from typing import Any

import pandas as pd
import requests
import structlog

logger = structlog.get_logger(__name__)


class FMPProviderError(RuntimeError):
    """A provider failure whose message never includes the API key or response body."""

    def __init__(self, endpoint: str, status_code: int | None = None) -> None:
        self.endpoint = endpoint
        self.status_code = status_code
        status = f" (HTTP {status_code})" if status_code is not None else ""
        super().__init__(f"FMP {endpoint} is unavailable{status}")


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


class FMPUtils:
    """Fetch real FMP data without putting credentials in errors or log messages."""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://financialmodelingprep.com/stable"

    def _get_json(self, endpoint: str, **parameters: Any) -> Any:
        params = {**parameters, "apikey": self.api_key}
        try:
            response = requests.get(f"{self.base_url}/{endpoint}", params=params, timeout=15)
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            logger.warning("FMP request failed", endpoint=endpoint, status_code=status, error_type=type(exc).__name__)
            raise FMPProviderError(endpoint, status) from None

    def _rows(self, endpoint: str, **parameters: Any) -> list[dict[str, Any]]:
        payload = self._get_json(endpoint, **parameters)
        if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
            raise FMPProviderError(endpoint)
        return payload

    def get_company_profile(self, ticker_symbol: str) -> str:
        """Return only fields actually supplied by the company-profile endpoint."""
        profiles = self._rows("profile", symbol=ticker_symbol)
        if not profiles:
            return ""
        profile = profiles[0]
        fields = (
            ("Company", profile.get("companyName")),
            ("Ticker", profile.get("symbol")),
            ("Sector", profile.get("sector")),
            ("Industry", profile.get("industry")),
            ("Country", profile.get("country")),
            ("Exchange", profile.get("exchange")),
            ("IPO date", profile.get("ipoDate")),
            ("Market capitalization", profile.get("marketCap", profile.get("mktCap"))),
            ("Currency", profile.get("currency")),
            ("Description", profile.get("description")),
        )
        return "\n".join(f"{label}: {value}" for label, value in fields if value is not None and value != "")

    def get_statements(self, ticker_symbol: str, years: int = 5) -> dict[str, Any]:
        """Return annual statement rows and current profile facts."""
        result: dict[str, Any] = {}
        for key, endpoint in (
            ("income", "income-statement"),
            ("balance", "balance-sheet-statement"),
            ("cash_flow", "cash-flow-statement"),
        ):
            result[key] = self._rows(endpoint, symbol=ticker_symbol, period="annual", limit=years)
        profiles = self._rows("profile", symbol=ticker_symbol)
        profile = profiles[0] if profiles else {}
        result.update(
            sector=profile.get("sector"),
            industry=profile.get("industry"),
            sic_code=profile.get("sicCode") or profile.get("sic"),
            market_cap=profile.get("marketCap", profile.get("mktCap")),
            market_cap_currency=profile.get("currency"),
        )
        return result

    def get_financial_metrics(self, ticker_symbol: str, years: int = 4) -> pd.DataFrame:
        """Return a date-aligned summary; unavailable figures remain missing."""
        income = self._rows("income-statement", symbol=ticker_symbol, period="annual", limit=years)
        ratios = self._rows("ratios", symbol=ticker_symbol, period="annual", limit=years)
        ratios_by_date = {row.get("date"): row for row in ratios if row.get("date")}
        columns: dict[str, dict[str, Any]] = {}
        for row in income:
            date = str(row.get("date") or "")
            if not date:
                continue
            ratio = ratios_by_date.get(date, {})
            revenue = _number(row.get("revenue"))
            gross_profit = _number(row.get("grossProfit"))
            ebitda = _number(row.get("ebitda"))
            net_income = _number(row.get("netIncome"))
            columns[date[:4]] = {
                "Reporting Currency": row.get("reportedCurrency"),
                "Revenue": round(revenue / 1e6) if revenue is not None else None,
                "Gross Margin": round(gross_profit / revenue, 2)
                if gross_profit is not None and revenue not in (None, 0) else None,
                "EBITDA": round(ebitda / 1e6) if ebitda is not None else None,
                "Net Income": round(net_income / 1e6) if net_income is not None else None,
                "EPS": _number(row.get("eps")),
                "PE Ratio": _number(ratio.get("priceToEarningsRatio")),
                "PB Ratio": _number(ratio.get("priceToBookRatio")),
            }
        return pd.DataFrame(columns).sort_index(axis=1)

    def get_company_news(
        self, ticker_symbol: str, start_date: str, end_date: str, max_news: int = 10
    ) -> pd.DataFrame:
        rows = self._rows(
            "news/stock",
            symbols=ticker_symbol,
            **{"from": start_date, "to": end_date, "limit": max_news},
        )
        return pd.DataFrame(
            [
                {
                    "date": row.get("publishedDate"),
                    "headline": row.get("title"),
                    "summary": (row.get("text") or "")[:200],
                    "url": row.get("url"),
                }
                for row in rows[:max_news]
            ]
        )

    def get_earning_calls(self, ticker_symbol: str, year: str = "latest", quarter: Any = None) -> str:
        """Retrieve an actual transcript for the latest available requested fiscal period."""
        dates = self._rows("earning-call-transcript-dates", symbol=ticker_symbol)
        candidates: list[tuple[int, int]] = []
        requested_quarter = str(quarter).upper().removeprefix("Q") if quarter is not None else None
        for row in dates:
            try:
                fiscal_year = int(row.get("year") or row.get("fiscalYear"))
                quarter_number = int(str(row.get("quarter") or row.get("period")).upper().removeprefix("Q"))
            except (TypeError, ValueError):
                continue
            if (
                1 <= quarter_number <= 4
                and (year in (None, "latest") or str(fiscal_year) == str(year))
                and (requested_quarter is None or str(quarter_number) == requested_quarter)
            ):
                candidates.append((fiscal_year, quarter_number))
        if not candidates:
            return ""
        fiscal_year, quarter = max(candidates)
        transcripts = self._rows(
            "earning-call-transcript", symbol=ticker_symbol, year=fiscal_year, quarter=quarter
        )
        return str(transcripts[0].get("content") or "") if transcripts else ""

    def get_ratings(self, ticker_symbol: str) -> dict[str, Any]:
        rows = self._rows("ratings-snapshot", symbol=ticker_symbol)
        if not rows:
            return {}
        row = rows[0]
        return {
            "symbol": row.get("symbol"),
            "rating": row.get("rating"),
            "ratingScore": row.get("overallScore"),
            "ratingDetailsDCFScore": row.get("discountedCashFlowScore"),
            "ratingDetailsROEScore": row.get("returnOnEquityScore"),
            "ratingDetailsROAScore": row.get("returnOnAssetsScore"),
            "ratingDetailsDEScore": row.get("debtToEquityScore"),
            "ratingDetailsPEScore": row.get("priceToEarningsScore"),
            "ratingDetailsPBScore": row.get("priceToBookScore"),
        }

    def get_financial_scores(self, ticker_symbol: str) -> list[dict[str, Any]]:
        return self._rows("financial-scores", symbol=ticker_symbol)

    def get_sec_report(
        self, ticker_symbol: str, year: str = "latest", report_type: str = "10-K", quarter: Any = None
    ) -> dict[str, Any]:
        """Fetch bounded, real structured filing sections, never metadata alone."""
        if report_type not in {"10-K", "10-Q"}:
            return {"error": "Only 10-K and 10-Q structured filings are supported"}
        if year not in (None, "latest") and (not str(year).isdigit() or len(str(year)) != 4):
            return {"error": "A four-digit fiscal year or latest is required"}

        requested_quarter = str(quarter).upper().removeprefix("Q") if quarter is not None else None
        if requested_quarter and (report_type != "10-Q" or requested_quarter not in {"1", "2", "3"}):
            return {"error": "A 10-Q quarter must be Q1, Q2, or Q3"}

        statement: dict[str, Any] = {}
        report: Any = None
        if year not in (None, "latest"):
            fiscal_year = str(year)
            candidates = (
                ["FY"] if report_type == "10-K"
                else [f"Q{requested_quarter}"] if requested_quarter
                else ["Q3", "Q2", "Q1"]
            )
            period = candidates[0]
            for candidate in candidates:
                report = self._get_json(
                    "financial-reports-json", symbol=ticker_symbol, year=fiscal_year, period=candidate
                )
                if isinstance(report, dict) and report:
                    period = candidate
                    break
        else:
            period_kind = "annual" if report_type == "10-K" else "quarter"
            statements = self._rows("income-statement", symbol=ticker_symbol, period=period_kind, limit=5)
            periods = []
            for row in statements:
                fiscal_year = str(row.get("fiscalYear") or "")
                period = str(row.get("period") or "")
                valid_period = period == "FY" if report_type == "10-K" else period in {"Q1", "Q2", "Q3"}
                if fiscal_year.isdigit() and valid_period and (
                    not requested_quarter or period == f"Q{requested_quarter}"
                ):
                    periods.append((fiscal_year, period, row))
            if not periods:
                return {"error": f"No {report_type} financial report was returned for the requested period"}
            fiscal_year, period, statement = max(periods, key=lambda item: (item[0], item[1]))
            report = self._get_json(
                "financial-reports-json", symbol=ticker_symbol, year=fiscal_year, period=period
            )
        if not isinstance(report, dict):
            raise FMPProviderError("financial-reports-json")

        excerpt: dict[str, list[Any]] = {}
        remaining = 40000
        truncated = False
        for term in ("DOCUMENT AND ENTITY", "INCOME STATEMENTS", "BALANCE SHEETS", "CASH FLOWS", "RISK", "BUSINESS"):
            for name, rows in report.items():
                if term not in name.upper() or name in excerpt or not isinstance(rows, list):
                    continue
                selected = []
                for row in rows:
                    size = len(json.dumps(row, ensure_ascii=False, default=str))
                    if size > remaining:
                        truncated = True
                        continue
                    selected.append(row)
                    remaining -= size
                if selected:
                    excerpt[name] = selected
        if not excerpt:
            return {"error": "The provider returned no usable structured filing sections"}
        return {
            "ticker": ticker_symbol,
            "type": report_type,
            "fiscal_year": fiscal_year,
            "period": period,
            "filing_date": statement.get("filingDate"),
            "accepted_date": statement.get("acceptedDate"),
            "cik": statement.get("cik"),
            "source": "FMP structured SEC financial report",
            "filing_content": excerpt,
            "excerpt_truncated": truncated,
        }
