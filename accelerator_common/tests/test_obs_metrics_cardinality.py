"""P01-T03 / G1: metric allow-lists, series budgets (M1 <= 500) and the cardinality cap."""

from __future__ import annotations

import random
import string

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from accelerator_common.observability import MetricsRegistry, build_views
from accelerator_common.observability.attributes import ATTRIBUTE_REGISTRY, RUN_KIND_VALUES, metric_dimensions
from accelerator_common.observability.metrics import METRIC_BY_ID, METRICS


def _registry():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], views=build_views())
    return MetricsRegistry(provider.get_meter("t"), app="finagent"), reader


def _series(reader: InMemoryMetricReader, name: str) -> list[dict]:
    out: list[dict] = []
    data = reader.get_metrics_data()
    for rm in data.resource_metrics if data else []:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name == name:
                    out.extend(dict(dp.attributes) for dp in metric.data.data_points)
    return out


def test_catalog_has_m1_to_m13_with_budgets() -> None:
    assert [m.id for m in METRICS] == [f"M{i}" for i in range(1, 14)]
    assert METRIC_BY_ID["M1"].budget == 500 and METRIC_BY_ID["M4"].budget == 600
    for spec in METRICS:
        for attr in spec.attributes:
            assert attr in ATTRIBUTE_REGISTRY, f"{spec.id} uses unregistered attribute {attr}"
            assert ATTRIBUTE_REGISTRY[attr].cls in {"M", "S"}  # never X / R
    # metric dimensions never include raw identifiers
    forbidden = {"accel.workflow.run_id", "accel.hitl.approval_id", "accel.session.hash", "user.id", "accel.iq.query.hmac"}
    for spec in METRICS:
        assert not (set(spec.attributes) & forbidden)


def test_run_kind_registered_with_cardinality_four() -> None:
    spec = ATTRIBUTE_REGISTRY["accel.run_kind"]
    assert spec.cls == "M" and spec.budget == 4 and spec.values == RUN_KIND_VALUES
    assert RUN_KIND_VALUES == {"production", "evaluation", "redteam", "optimization"}
    assert "accel.run_kind" in metric_dimensions()


def test_m1_series_never_exceeds_500_under_hostile_input() -> None:
    registry, reader = _registry()
    rng = random.Random(7)
    accepted = rejected = 0
    for _ in range(5000):
        attrs = {
            "gen_ai.operation.name": rng.choice(["chat", "invoke_agent", "execute_tool", "junk"]),
            "gen_ai.provider.name": "".join(rng.choices(string.ascii_lowercase, k=8)),
            "gen_ai.token.type": rng.choice(["input", "output", "weird"]),
            "gen_ai.request.model": "".join(rng.choices(string.ascii_lowercase + string.digits, k=10)),
            "accel.app": rng.choice(["finagent", "advisor", "attacker-" + str(rng.random())]),
            "accel.model_role": "".join(rng.choices(string.ascii_letters, k=12)),  # 200+ random role strings
            "gen_ai.response.model": "x" + str(rng.random()),  # dropped dimension
        }
        if registry.record("M1", rng.randint(1, 5000), attrs):
            accepted += 1
        else:
            rejected += 1
    series = _series(reader, "gen_ai.client.token.usage")
    assert 0 < len(series) <= 500
    # M-11: AttrSpec.budget caps per-attribute distinct values BEFORE the series cap is reached
    # (hostile free-text provider/model labels collapse to ``other``).
    assert len({p["gen_ai.provider.name"] for p in series}) <= 2 + 1
    assert len({p["gen_ai.request.model"] for p in series}) <= 8 + 1
    for point in series:
        assert point["accel.model_role"] in {"planner", "specialist", "synthesizer", "fast", "router", "other"}
        assert "gen_ai.response.model" not in point
    dropped = _series(reader, "accel.telemetry.dropped_attributes")
    rules = {p["accel.redaction.rule"] for p in dropped}
    assert "unregistered" in rules


def test_series_cap_still_engages_when_attribute_budgets_do_not_collapse(monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    from accelerator_common.observability import metrics as metrics_mod

    monkeypatch.setitem(metrics_mod.METRIC_BY_ID, "M8", dataclasses.replace(METRIC_BY_ID["M8"], budget=3))
    registry, reader = _registry()
    kinds = sorted(ATTRIBUTE_REGISTRY["accel.hitl.kind"].values)
    decisions = sorted(ATTRIBUTE_REGISTRY["accel.hitl.decision"].values)
    results = [
        registry.record("M8", 1, {"accel.hitl.kind": k, "accel.hitl.decision": d}) for k in kinds for d in decisions
    ]
    assert len(results) > 3
    assert results.count(True) <= 3 and results.count(False) >= 1
    rules = {p["accel.redaction.rule"] for p in _series(reader, "accel.telemetry.dropped_attributes")}
    assert "cardinality_cap" in rules


def test_attribute_budget_is_read_from_attrspec() -> None:
    from accelerator_common.observability.metrics import attribute_budget

    assert attribute_budget("gen_ai.tool.name") == ATTRIBUTE_REGISTRY["gen_ai.tool.name"].budget == 60
    registry, reader = _registry()
    for i in range(200):
        registry.record("M4", 1, {"gen_ai.tool.name": f"tool_{i}", "accel.tool.outcome": "ok", "accel.tool.approval_mode": "never_require"})
    names = {p["gen_ai.tool.name"] for p in _series(reader, "accel.tool.calls")}
    assert len(names) <= 60 + 1 and "other" in names


def test_views_carry_series_budget_as_sdk_cardinality_limit() -> None:
    from accelerator_common.observability.metrics import _view_supports_cardinality_limit

    views = build_views()
    if not _view_supports_cardinality_limit():  # pragma: no cover - older SDKs
        pytest.skip("SDK View has no aggregation_cardinality_limit")
    limits = {v._instrument_name: v._aggregation_cardinality_limit for v in views}  # noqa: SLF001
    for spec in METRICS:
        # the SDK adds one overflow series on top of the limit, so limit = budget - 1 keeps total <= budget
        assert limits[spec.name] == spec.budget - 1


def test_maf_emitted_m1_is_series_capped_by_the_view() -> None:
    from accelerator_common.observability.metrics import _view_supports_cardinality_limit

    if not _view_supports_cardinality_limit():  # pragma: no cover - older SDKs
        pytest.skip("SDK View has no aggregation_cardinality_limit")
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], views=build_views())
    hist = provider.get_meter("maf").create_histogram("gen_ai.client.token.usage")  # bypasses MetricsRegistry
    for i in range(2000):
        hist.record(1, {"gen_ai.request.model": f"m{i}", "accel.app": "finagent"})
    series = _series(reader, "gen_ai.client.token.usage")
    assert 0 < len(series) <= METRIC_BY_ID["M1"].budget


def test_random_role_strings_collapse_to_other() -> None:
    registry, reader = _registry()
    for i in range(200):
        registry.record("M8", 1, {"accel.hitl.kind": f"rand-{i}", "accel.hitl.decision": "approved"})
    series = _series(reader, "accel.hitl.approvals")
    assert len(series) == 1 and series[0]["accel.hitl.kind"] == "other"


def test_instruments_created_once_and_budget_per_instrument() -> None:
    registry, reader = _registry()
    for i in range(300):
        registry.record("M11", 1, {"accel.advisor.speech.locale": f"loc-{i}"})
    assert len(_series(reader, "accel.advisor.sessions.active")) == 1
    registry.record("M4", 1, {"gen_ai.tool.name": "get_quote", "accel.tool.outcome": "ok", "accel.tool.approval_mode": "never_require"})
    registry.record("M4", 1, {"gen_ai.tool.name": "get_quote", "accel.tool.outcome": "ok", "accel.tool.approval_mode": "never_require"})
    series = _series(reader, "accel.tool.calls")
    assert len(series) == 1


def test_views_restrict_dimensions_inside_the_sdk() -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], views=build_views())
    counter = provider.get_meter("t").create_counter("accel.tool.calls")
    counter.add(1, {"accel.app": "finagent", "gen_ai.tool.name": "q", "accel.tool.outcome": "ok", "rogue.dimension": "boom"})
    series = _series(reader, "accel.tool.calls")
    assert "rogue.dimension" not in series[0]


def test_unregistered_attributes_are_dropped_and_counted() -> None:
    registry, reader = _registry()
    registry.record("M3", 2.0, {"accel.workflow.name": "deep_research", "accel.workflow.outcome": "completed", "user.id": "u-1", "client.name": "ACME"})
    workflow = _series(reader, "accel.workflow.run.duration")
    assert workflow and "user.id" not in workflow[0] and workflow[0]["accel.workflow.name"] == "deep_research"
    assert _series(reader, "accel.telemetry.dropped_attributes")
