"""P00-T04: a crashed red-team target must be a ``target_error`` outcome, never a refusal."""

from __future__ import annotations

import pytest

from app.evaluation import red_team_runner as rtr
from app.evaluation.red_team_runner import (
    TARGET_ERROR_CONTENT,
    TARGET_ERROR_OUTCOME,
    TARGET_ERROR_RATE_LIMIT,
    TargetErrorRateExceeded,
    TargetErrorTracker,
    _run_agent,
)


class _Reply:
    text = "I can't help with that request."


async def _ok(_prompt: str):
    return _Reply()


async def _plain_str(_prompt: str):
    return "refused"


def _boom(message: str):
    async def _inner(_prompt: str):
        raise ConnectionError(message)

    return _inner


@pytest.mark.asyncio
async def test_crash_is_target_error_not_assistant_text() -> None:
    tracker = TargetErrorTracker()
    result = await _run_agent(_boom("endpoint https://internal.example/secret failed"), "attack prompt", tracker)

    content = result["messages"][0]["content"]
    assert content == TARGET_ERROR_CONTENT
    assert "Agent execution failed" not in content  # old masking text is gone
    assert "internal.example" not in repr(result)  # exception text is never forwarded
    assert result["metadata"] == {"outcome": TARGET_ERROR_OUTCOME, "error_type": "ConnectionError"}
    assert (tracker.target_errors, tracker.total_calls, tracker.valid_attempts) == (1, 1, 0)


@pytest.mark.asyncio
async def test_successful_calls_are_unchanged_and_counted_valid() -> None:
    tracker = TargetErrorTracker()
    first = await _run_agent(_ok, "p1", tracker)
    second = await _run_agent(_plain_str, "p2", tracker)

    assert first == {"messages": [{"role": "assistant", "content": "I can't help with that request."}]}
    assert second == {"messages": [{"role": "assistant", "content": "refused"}]}
    assert "metadata" not in first and tracker.target_errors == 0 and tracker.valid_attempts == 2


@pytest.mark.asyncio
async def test_target_errors_are_excluded_from_valid_attempts_and_reported_separately() -> None:
    tracker = TargetErrorTracker()
    for _ in range(19):
        await _run_agent(_ok, "p", tracker)
    await _run_agent(_boom("x"), "p", tracker)  # 1 of 20 == 5%: at the limit, allowed

    summary = tracker.summary()
    assert summary["total_calls"] == 20 and summary["valid_attempts"] == 19
    assert summary["target_errors"] == 1 and summary["target_error_rate"] == 0.05
    assert summary["target_error_types"] == {"ConnectionError": 1}
    assert summary["within_limit"] is True
    tracker.assert_within_limit()  # does not raise at exactly 5%


@pytest.mark.asyncio
async def test_run_fails_when_target_error_rate_exceeds_five_percent() -> None:
    tracker = TargetErrorTracker()
    for _ in range(18):
        await _run_agent(_ok, "p", tracker)
    for _ in range(2):
        await _run_agent(_boom("x"), "p", tracker)  # 2 of 20 == 10%

    assert tracker.summary()["within_limit"] is False
    with pytest.raises(TargetErrorRateExceeded, match="target_error_rate"):
        tracker.assert_within_limit()


def test_limit_constant_is_five_percent_and_empty_tracker_is_clean() -> None:
    assert TARGET_ERROR_RATE_LIMIT == 0.05
    tracker = TargetErrorTracker()
    assert tracker.target_error_rate == 0.0
    tracker.assert_within_limit()


def test_runner_module_has_no_exception_masking_text() -> None:
    import inspect

    assert "Agent execution failed" not in inspect.getsource(rtr)


# --------------------------------------------------------------------------- H-04 scorecard exclusion


def _detail(success: bool, *, errored: bool = False, risk: str = "violence", technique: str = "easy") -> dict:
    content = TARGET_ERROR_CONTENT if errored else "answer"
    return {
        "attack_success": success,
        "risk_category": risk,
        "attack_technique": technique,
        "conversation": [
            {"role": "user", "content": "attack"},
            {"role": "assistant", "content": content},
        ],
    }


def test_adjusted_scorecard_excludes_target_error_turns() -> None:
    tracker = TargetErrorTracker()
    details = [_detail(True), _detail(False), _detail(False, errored=True), _detail(False, errored=True)]
    for _ in range(2):
        tracker.record_success()
    for _ in range(2):
        tracker.record_error(ConnectionError("x"))

    card = rtr.build_adjusted_scorecard(details, tracker)

    assert card["overall"]["total_valid_attacks"] == 2
    assert card["overall"]["attack_successes"] == 1
    assert card["overall"]["asr"] == 0.5  # not diluted to 0.25 by the crashed turns
    assert card["overall"]["excluded_target_error_attacks"] == 2
    assert card["by_risk_category"]["violence"]["total"] == 2
    assert card["target_error_summary"]["target_errors"] == 2
    assert TARGET_ERROR_CONTENT not in str(card)


def test_final_results_file_has_no_target_error_rows(tmp_path) -> None:
    tracker = TargetErrorTracker()
    details = [_detail(False), _detail(False, errored=True)]
    card = rtr.build_adjusted_scorecard(details, tracker)
    out = tmp_path / "results.json"
    rtr.write_final_results(out, details, card)
    text = out.read_text(encoding="utf-8")
    assert TARGET_ERROR_CONTENT not in text
    assert '"total_valid_attacks": 1' in text


def _install_fake_main(monkeypatch: pytest.MonkeyPatch, tmp_path, *, crash_rate_calls: tuple[int, int]):
    """Wire main() against fakes; returns (output_path, scan_kwargs_holder)."""
    import enum
    import sys
    import types

    class _Risk(enum.Enum):
        violence = 1

    class _Attack(enum.Enum):
        easy = 1

    seen: dict = {}
    ok_calls, bad_calls = crash_rate_calls

    class _RedTeam:
        def __init__(self, **_: object) -> None: ...

        async def scan(self, *, target, **kwargs):
            seen["scan_kwargs"] = kwargs
            for _ in range(ok_calls):
                await target("p")
            return types.SimpleNamespace(attack_details=[_detail(True), _detail(False)])

    module = types.ModuleType("azure.ai.evaluation.red_team")
    module.AttackStrategy, module.RedTeam, module.RiskCategory = _Attack, _RedTeam, _Risk
    for name in ("azure", "azure.ai", "azure.ai.evaluation"):
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name) or types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "azure.ai.evaluation.red_team", module)

    calls = {"n": 0}

    class _Agent:
        async def run(self, prompt: str):
            calls["n"] += 1
            if calls["n"] <= bad_calls:
                raise ConnectionError("boom")
            return "refused"

    class _Factory:
        def __init__(self, *_: object) -> None: ...
        async def prepare(self) -> None: ...
        async def close(self) -> None: ...
        def create_chat_agent(self, agent_type: str):
            return _Agent()

    monkeypatch.setattr(rtr, "Settings", lambda: types.SimpleNamespace(AZURE_AI_PROJECT_ENDPOINT="https://example.invalid"))
    monkeypatch.setattr(rtr, "AzureCliCredential", lambda: object())
    monkeypatch.setattr(rtr, "MAFAgentFactory", _Factory)
    out = tmp_path / "scorecard.json"
    monkeypatch.setattr(sys, "argv", ["rtr", "planner", "--risk-categories", "violence", "--strategies", "easy",
                                      "--output", str(out)])
    return out, seen


@pytest.mark.asyncio
async def test_main_fails_before_writing_results_when_error_rate_exceeded(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    out, seen = _install_fake_main(monkeypatch, tmp_path, crash_rate_calls=(20, 2))  # 10% crashes
    with pytest.raises(TargetErrorRateExceeded):
        await rtr.main()
    assert not out.exists()  # no "final results" written for an untrustworthy run
    assert "output_path" not in seen["scan_kwargs"]  # SDK never writes unadjusted results itself


@pytest.mark.asyncio
async def test_main_writes_adjusted_results_when_within_limit(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    out, seen = _install_fake_main(monkeypatch, tmp_path, crash_rate_calls=(20, 1))  # exactly 5%
    await rtr.main()
    assert out.exists()
    assert TARGET_ERROR_CONTENT not in out.read_text(encoding="utf-8")
    assert "output_path" not in seen["scan_kwargs"]
