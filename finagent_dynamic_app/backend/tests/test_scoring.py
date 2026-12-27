"""COND-RAI-04: deterministic scoring tests. Inputs are synthetic and hand-computed."""

from __future__ import annotations

from app.analytics.scoring import (
    StatementPeriod,
    compute_altman,
    compute_piotroski,
    compute_ratios,
    periods_from_fmp,
    render_scorecard_markdown,
)


def _p(period="2025", **kw):
    base = dict(
        revenue=1000.0, gross_profit=400.0, net_income=100.0, operating_income=150.0,
        operating_cash_flow=120.0, total_assets=1000.0, total_liabilities=500.0,
        current_assets=400.0, current_liabilities=200.0, long_term_debt=100.0,
        retained_earnings=300.0, total_equity=500.0, shares_outstanding=100.0, market_cap=2000.0,
    )
    base.update(kw)
    return StatementPeriod(period=period, **base)


def test_ratios_hand_computed():
    r = compute_ratios(_p())
    assert r["gross_margin"] == 0.4 and r["roa"] == 0.1 and r["current_ratio"] == 2.0
    assert r["debt_to_equity"] == 1.0 and r["asset_turnover"] == 1.0


def test_ratio_zero_denominator_is_none():
    assert compute_ratios(_p(revenue=0.0))["gross_margin"] is None


def test_piotroski_all_nine():
    prior = _p("2024", net_income=50.0, gross_profit=300.0, current_assets=300.0, long_term_debt=200.0,
               shares_outstanding=110.0, revenue=800.0)
    res = compute_piotroski(_p(), prior)
    assert res.status == "computed" and res.score == 9 and res.band() == "high (7-9)"


def test_piotroski_zero_signals_possible():
    cur = _p(net_income=-10.0, operating_cash_flow=-5.0, long_term_debt=300.0, shares_outstanding=200.0,
             gross_profit=100.0, current_assets=100.0, revenue=500.0)
    prior = _p("2024")
    res = compute_piotroski(cur, prior)
    # Only F4 holds (CFO -5 > net income -10); every other signal is false.
    assert res.score == 1 and res.signals["F4_cfo_exceeds_net_income"] is True


def test_piotroski_missing_input_is_unavailable_not_guessed():
    res = compute_piotroski(_p(operating_cash_flow=None), _p("2024"))
    assert res.status == "insufficient_data" and res.score is None and "F2_cfo_positive" in res.missing


def test_altman_zpp_requires_verified_non_manufacturer_classification():
    res = compute_altman(_p(), sector="Technology", is_manufacturer=False)
    # X1=.2 X2=.3 X3=.15 X4=1.0 -> 1.312+0.978+1.008+1.05
    assert res.model == "Z''" and res.value == 4.348 and res.zone == "safe"


def test_altman_original_z_for_manufacturer():
    res = compute_altman(_p(), is_manufacturer=True)
    # X4=2000/500=4 ; 1.2*.2+1.4*.3+3.3*.15+.6*4+1.0*1 = .24+.42+.495+2.4+1 = 4.555
    assert res.model == "Z" and res.value == 4.555 and res.zone == "safe"


def test_altman_distress_zone():
    res = compute_altman(
        _p(retained_earnings=-400.0, operating_income=-50.0, total_equity=10.0),
        is_manufacturer=False,
    )
    assert res.status == "computed" and res.zone == "distress"


def test_altman_uses_sic_code_and_abstains_when_classification_is_missing():
    manufacturer = compute_altman(_p(), sic_code="3571")
    unknown = compute_altman(_p(), sector="Technology")
    assert manufacturer.model == "Z"
    assert unknown.status == "insufficient_data" and unknown.model is None
    assert "manufacturer classification" in unknown.missing[0]


def test_altman_suppressed_for_financials_and_reits():
    for sector, industry in (("Financial Services", None), ("Real Estate", None), ("Industrials", "REIT - Retail")):
        res = compute_altman(_p(), sector=sector, industry=industry)
        assert res.status == "suppressed" and res.value is None and "financial institutions and REITs" in res.caveat


def test_altman_missing_inputs():
    assert compute_altman(_p(retained_earnings=None), is_manufacturer=False).status == "insufficient_data"


def test_altman_does_not_suppress_industry_names_containing_bank():
    res = compute_altman(_p(), industry="Riverbank Industrial Materials")
    assert res.status == "insufficient_data"
    assert res.caveat is None


def test_periods_from_fmp_join_and_scorecard():
    inc = [{"date": "2025-12-31", "revenue": 10, "grossProfit": 4}, {"date": "2024-12-31", "revenue": 8}]
    bal = [{"date": "2025-12-31", "totalAssets": 20}]
    periods = periods_from_fmp(inc, bal, [], market_cap=5)
    assert [p.period for p in periods] == ["2025-12-31", "2024-12-31"]
    assert periods[0].total_assets == 20 and periods[0].market_cap == 5 and periods[1].market_cap is None
    md = render_scorecard_markdown("TEST", periods)
    assert "not LLM-derived" in md and "unavailable" in md


def test_scorecard_empty_abstains():
    assert "no ratios or scores were computed" in render_scorecard_markdown("TEST", [])
