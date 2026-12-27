"""Privacy core: deterministic validators, the ``RedactedText`` type guard and the managed PII redaction service.

The Azure AI Language client in these tests is a labelled UNIT-TEST DOUBLE (``FakeLanguageClient``): they prove the
service's wiring, ordering and fail-closed behaviour - not the managed service's detection coverage (that is the G3
canary gate). Synthetic canaries only; no real client data.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

import pytest

from app.privacy import validators
from app.privacy.pii_service import MAX_DOC_CHARS, MAX_DOCS_PER_REQUEST, PiiRedactionService, PiiStatus
from app.privacy.redacted import (
    REASON_AUTH,
    REASON_INVALID_INPUT,
    REASON_NOT_CONFIGURED,
    REASON_RESIDUAL,
    REASON_SERVICE_ERROR,
    REASON_TIMEOUT,
    REASON_TRUNCATED,
    REASON_UNREACHABLE,
    SOURCE_EMPTY,
    SOURCE_LOCAL_DEV,
    SOURCE_MANAGED,
    PiiRedactionDenied,
    RawTextRejected,
    RedactedSegment,
    RedactedText,
    join_segments,
    require_redacted,
    require_redacted_segments,
    safe_speaker_label,
)

from conftest import CANARIES, EMAIL, NAME, RAW_TEXT, SSN, FakeLanguageClient, make_pii, make_settings, record_logs

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

APP_DIR = Path(__file__).resolve().parents[1] / "app"


# ================================================================================================== validators
@pytest.mark.parametrize(
    "text,category",
    [
        (f"my social is {SSN} ok", "SSN"),
        (f"reach me at {EMAIL} later", "EMAIL"),
        ("call (555) 010-0199 tomorrow", "PHONE"),
        ("the server is 192.168.10.44 today", "IP"),
        ("card 4111 1111 1111 1111 expires soon", "CARD"),
        ("routing number 021000021 please", "ROUTING"),
        ("IBAN GB82 WEST 1234 5698 7654 32 is mine", "IBAN"),
        ("account number 000123456789 for the IRA", "ACCOUNT"),
        ("I was born on March 3, 1961 in Ohio", "DOB"),
        ("I live at 42 Maple Street apt 3", "ADDRESS"),
        ("write to P.O. Box 1234", "ADDRESS"),
    ],
)
def test_validators_find_each_identifier_class(text: str, category: str) -> None:
    redacted, counts = validators.apply_spans(text, validators.find_pii_spans(text))
    assert category.lower() in counts, (text, counts)
    assert not validators.contains_pii(redacted)


@pytest.mark.parametrize(
    "text",
    [
        "The portfolio returned 7.5% over 10 years and holds $250,000 in bonds.",
        "In 2024 the target allocation is 60/40 with a 4% withdrawal rate.",
        "We met on 03/14/2025 to discuss a 529 plan and a Roth conversion.",
        "Risk tolerance is moderate; the horizon is 15 years.",
    ],
)
def test_validators_do_not_flag_financial_amounts_percentages_or_years(text: str) -> None:
    assert validators.find_pii_spans(text) == []


def test_validators_checksums() -> None:
    assert validators.luhn_valid("4111111111111111")
    assert not validators.luhn_valid("4111111111111112")
    assert validators.aba_valid("021000021")
    assert not validators.aba_valid("021000022")
    assert validators.iban_valid("GB82WEST12345698765432")
    assert not validators.iban_valid("GB82WEST12345698765433")


def test_validators_are_linear_on_large_adversarial_input() -> None:
    hostile = ("1 " * 40_000) + ("a" * 20_000) + (" Capital City, ST " * 2_000)
    started = time.perf_counter()
    validators.find_pii_spans(hostile)
    assert time.perf_counter() - started < 10, "a deterministic validator is super-linear (ReDoS)"


def test_apply_spans_tokens_contain_no_digits() -> None:
    for token in validators.TOKENS.values():
        assert not re.search(r"\d", token), token


def test_managed_category_mapping_never_echoes_service_text() -> None:
    assert validators.map_managed_category("Person") == "NAME"
    assert validators.map_managed_category("USSocialSecurityNumber") == "SSN"
    assert validators.map_managed_category("SomethingNew-secret-value") == "PII"


# ============================================================================================ type guard
def test_redacted_text_cannot_be_constructed_outside_the_service() -> None:
    with pytest.raises(RawTextRejected):
        RedactedText(text="raw", entity_counts=(), source=SOURCE_MANAGED)
    with pytest.raises(RawTextRejected):
        RedactedText(text="raw", entity_counts=(), source=SOURCE_MANAGED, _issuer=object())
    with pytest.raises(RawTextRejected):
        RedactedSegment(text="a plain string")  # type: ignore[arg-type]


def test_require_redacted_rejects_str_without_echoing_it() -> None:
    with pytest.raises(RawTextRejected) as excinfo:
        require_redacted(RAW_TEXT, "transcript")
    assert not any(canary in str(excinfo.value) for canary in CANARIES)
    with pytest.raises(RawTextRejected):
        require_redacted_segments([{"text": RAW_TEXT}])


def test_safe_speaker_label_is_a_whitelist() -> None:
    assert safe_speaker_label("Advisor") == "advisor"
    assert safe_speaker_label("speaker 2") == "speaker_2"
    assert safe_speaker_label(NAME) == "unknown"
    assert safe_speaker_label(None) == "unknown"


async def test_join_downgrades_the_source_when_any_part_is_not_managed() -> None:
    managed = await make_pii().redact_text("one two three four five six")
    local = await PiiRedactionService(None, allow_local_dev_fallback=True).redact_text("seven eight nine ten")
    assert managed.is_managed and not local.is_managed
    assert RedactedText.join([managed, managed]).source == SOURCE_MANAGED
    assert RedactedText.join([managed, local]).source == SOURCE_LOCAL_DEV
    assert RedactedText.join([]).source == SOURCE_EMPTY
    assert RedactedText.empty().text == ""


# ===================================================================================== managed redaction
async def test_managed_redaction_removes_every_canary_and_labels_the_source() -> None:
    client = FakeLanguageClient()
    redacted = await make_pii(client).redact_text(RAW_TEXT)
    assert redacted.source == SOURCE_MANAGED and redacted.is_managed
    assert not any(canary in redacted.text for canary in CANARIES), redacted.text
    assert "retirement income" in redacted.text  # non-identifying content is preserved
    counts = redacted.counts
    assert counts.get("ssn") == 1 and counts.get("email") == 1 and counts.get("name", 0) >= 1
    # the managed service was asked in a privacy-preserving way
    kwargs = client.calls[0]["kwargs"]
    assert kwargs["disable_service_logs"] is True
    assert kwargs["string_index_type"] == "UnicodeCodePoint"


async def test_the_managed_service_is_called_with_the_raw_text_only_inside_the_service() -> None:
    """Raw text may only be handed to the managed service; the result is the only thing that leaves."""
    client = FakeLanguageClient()
    redacted = await make_pii(client).redact_text(RAW_TEXT)
    assert any(NAME in text for text in client.calls[0]["texts"])  # raw goes to the managed redactor ...
    assert NAME not in redacted.text  # ... and never out of it


async def test_managed_only_names_are_redacted_by_offset_across_chunks() -> None:
    filler = ("The portfolio discussion continued about diversification. " * 120).strip()
    text = f"{filler} Jane Roe asked about bonds. {filler} Later John Doe agreed. {filler}"
    assert len(text) > 2 * MAX_DOC_CHARS
    client = FakeLanguageClient()
    redacted = await make_pii(client).redact_text(text)
    assert "Jane Roe" not in redacted.text and "John Doe" not in redacted.text
    assert redacted.text.count("[NAME REDACTED]") == 2
    assert all(len(doc) <= MAX_DOC_CHARS for call in client.calls for doc in call["texts"])
    assert all(call["count"] <= MAX_DOCS_PER_REQUEST for call in client.calls)


async def test_a_name_split_across_a_chunk_cut_is_still_redacted() -> None:
    """A multi-word entity whose cut lands between its words must still be seen whole by the managed service."""
    # 'word ' * 898 = 4,490 chars; 'Jane Roe' then runs on without whitespace so the only cut before 4,500 is the
    # space between 'Jane' and 'Roe...' - without overlap the second window would start at 'Roe' and miss the name.
    text = ("word " * 898) + "Jane Roe" + ("x" * 30) + " and the plan continues for a long while afterwards"
    client = FakeLanguageClient(names=("Jane Roe",))
    redacted = await make_pii(client).redact_text(text)
    assert "Jane Roe" not in redacted.text and "Jane" not in redacted.text.replace("[NAME REDACTED]", "")
    assert len(client.calls[0]["texts"]) >= 2


def test_chunk_windows_overlap_make_progress_and_cover_the_text() -> None:
    from app.privacy.pii_service import CHUNK_OVERLAP_CHARS, _chunk_ranges

    text = ("lorem ipsum dolor sit amet " * 900).strip()
    ranges = _chunk_ranges(text)
    assert ranges[0][0] == 0 and ranges[-1][1] == len(text)
    for (a_start, a_end), (b_start, b_end) in zip(ranges, ranges[1:]):
        assert b_start > a_start and b_end > a_end
        assert a_end - b_start <= CHUNK_OVERLAP_CHARS  # bounded overlap
        assert b_start <= a_end  # no gap: every character is in at least one window
    assert all(end - start <= MAX_DOC_CHARS for start, end in ranges)
    assert _chunk_ranges("") == [] and _chunk_ranges("short") == [(0, 5)]
    assert _chunk_ranges("x" * 20_000)[-1][1] == 20_000  # unbroken text still terminates


async def test_many_chunks_are_batched_in_at_most_five_documents_per_call() -> None:
    text = ("alpha beta gamma delta " * 1200).strip()  # ~27k characters -> 7 chunks -> 2 calls
    client = FakeLanguageClient()
    await make_pii(client).redact_text(text)
    assert len(client.calls) >= 2
    assert max(call["count"] for call in client.calls) <= MAX_DOCS_PER_REQUEST


async def test_allowed_categories_pass_only_when_explicitly_allowed() -> None:
    text = "We discussed Acme Corp stock in detail."
    denied = await make_pii().redact_text(text)
    assert "Acme Corp" not in denied.text
    allowed = await make_pii(allowed_categories=("organization",)).redact_text(text)
    assert "Acme Corp" in allowed.text


async def test_empty_and_whitespace_text_is_empty_not_an_error() -> None:
    client = FakeLanguageClient()
    service = make_pii(client)
    assert (await service.redact_text("   \n")).source == SOURCE_EMPTY
    assert client.calls == []


async def test_non_string_input_is_denied_not_coerced() -> None:
    with pytest.raises(PiiRedactionDenied) as excinfo:
        await make_pii().redact_text(b"bytes")  # type: ignore[arg-type]
    assert excinfo.value.reason == REASON_INVALID_INPUT


# ===================================================================================== fail closed
class ClientAuthenticationError(Exception):  # name-matched exactly like the azure-core class
    pass


class ServiceRequestError(Exception):
    pass


@pytest.mark.parametrize(
    "failure,reason",
    [
        (asyncio.TimeoutError(), REASON_TIMEOUT),
        (ClientAuthenticationError(f"secret {SSN}"), REASON_AUTH),
        (ServiceRequestError(f"{EMAIL} unreachable"), REASON_UNREACHABLE),
        (RuntimeError(f"boom {NAME}"), REASON_SERVICE_ERROR),
    ],
)
async def test_every_managed_failure_is_a_content_free_denial(failure: BaseException, reason: str) -> None:
    service = make_pii(FakeLanguageClient(fail_with=failure))
    with pytest.raises(PiiRedactionDenied) as excinfo:
        await service.redact_text(RAW_TEXT)
    assert excinfo.value.reason == reason
    rendered = repr(excinfo.value) + str(excinfo.value)
    assert not any(canary in rendered for canary in CANARIES)
    assert excinfo.value.__cause__ is None
    assert service.counters["denied"] == 1


async def test_slow_managed_service_times_out_and_denies() -> None:
    class Slow(FakeLanguageClient):
        async def recognize_pii_entities(self, documents, **kwargs):
            await asyncio.sleep(5)

    with pytest.raises(PiiRedactionDenied) as excinfo:
        await make_pii(Slow(), timeout_seconds=0.05).redact_text(RAW_TEXT)
    assert excinfo.value.reason == REASON_TIMEOUT


@pytest.mark.parametrize(
    "client,reason",
    [
        (FakeLanguageClient(error_document=True), REASON_SERVICE_ERROR),
        (FakeLanguageClient(warnings=[type("W", (), {"code": "DocumentTruncated"})()]), REASON_TRUNCATED),
        (FakeLanguageClient(bad_offsets=True), REASON_SERVICE_ERROR),
    ],
)
async def test_malformed_or_truncated_service_answers_are_denied(client, reason) -> None:
    with pytest.raises(PiiRedactionDenied) as excinfo:
        await make_pii(client).redact_text(RAW_TEXT)
    assert excinfo.value.reason == reason


async def test_a_wrong_result_count_is_denied() -> None:
    class Short(FakeLanguageClient):
        async def recognize_pii_entities(self, documents, **kwargs):
            return []

    with pytest.raises(PiiRedactionDenied) as excinfo:
        await make_pii(Short()).redact_text(RAW_TEXT)
    assert excinfo.value.reason == REASON_SERVICE_ERROR


async def test_a_residual_match_after_redaction_is_quarantined(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.privacy import pii_service

    monkeypatch.setattr(pii_service, "apply_spans", lambda text, spans: (text, {}))
    with pytest.raises(PiiRedactionDenied) as excinfo:
        await make_pii().redact_text(f"social {SSN}")
    assert excinfo.value.reason == REASON_RESIDUAL


async def test_service_cancellation_propagates() -> None:
    class Hang(FakeLanguageClient):
        async def recognize_pii_entities(self, documents, **kwargs):
            await asyncio.sleep(30)

    task = asyncio.ensure_future(make_pii(Hang(), timeout_seconds=60).redact_text(RAW_TEXT))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_unconfigured_service_denies_and_never_passes_text_through() -> None:
    service = PiiRedactionService(None)
    assert service.status == PiiStatus("unavailable", REASON_NOT_CONFIGURED)
    assert not service.status.ready and not service.status.managed
    with pytest.raises(PiiRedactionDenied) as excinfo:
        await service.redact_text(RAW_TEXT)
    assert excinfo.value.reason == REASON_NOT_CONFIGURED


def test_from_settings_is_explicit_about_what_is_missing() -> None:
    no_endpoint = PiiRedactionService.from_settings(make_settings(), None)
    assert no_endpoint.status.mode == "unavailable" and no_endpoint.status.reason == REASON_NOT_CONFIGURED
    endpoint = "https://lang-test.cognitiveservices.azure.com/"
    no_credential = PiiRedactionService.from_settings(make_settings(language_endpoint=endpoint), None)
    assert no_credential.status.mode == "unavailable" and no_credential.status.reason == REASON_AUTH


async def test_from_settings_builds_a_keyless_async_client() -> None:
    from azure.ai.textanalytics.aio import TextAnalyticsClient

    from conftest import AsyncTokenCred

    credential = AsyncTokenCred()
    service = PiiRedactionService.from_settings(
        make_settings(language_endpoint="https://lang-test.cognitiveservices.azure.com/"), credential
    )
    try:
        assert isinstance(service._client, TextAnalyticsClient)  # noqa: SLF001 - proves the managed client is real
        assert service.status.mode == "managed" and service.status.managed
    finally:
        await service.aclose()


def test_from_settings_refuses_a_key_credential() -> None:
    from azure.core.credentials import AzureKeyCredential

    from accelerator_common.identity.credentials import KeylessCredentialRequired

    with pytest.raises(KeylessCredentialRequired):
        PiiRedactionService.from_settings(
            make_settings(language_endpoint="https://lang-test.cognitiveservices.azure.com/"), AzureKeyCredential("k")
        )


# ============================================================================== local-development fallback
async def test_the_regex_fallback_is_explicit_labelled_and_never_reported_as_managed() -> None:
    service = PiiRedactionService(None, allow_local_dev_fallback=True)
    assert service.status.mode == "local_dev_regex" and service.status.ready and not service.status.managed
    redacted = await service.redact_text(RAW_TEXT)
    assert redacted.source == SOURCE_LOCAL_DEV and not redacted.is_managed
    assert SSN not in redacted.text and EMAIL not in redacted.text
    assert service.counters["fallback"] == 1


async def test_a_managed_failure_with_the_fallback_on_is_labelled_not_hidden() -> None:
    service = make_pii(FakeLanguageClient(fail_with=RuntimeError("x")), allow_local_dev_fallback=True)
    assert service.status.mode == "managed_with_local_dev_fallback"
    redacted = await service.redact_text(RAW_TEXT)
    assert redacted.source == SOURCE_LOCAL_DEV
    ok = await make_pii(allow_local_dev_fallback=True).redact_text(RAW_TEXT)
    assert ok.source == SOURCE_MANAGED  # a managed success is never mislabelled


async def test_redaction_logs_carry_codes_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.privacy import pii_service

    recorder = record_logs(monkeypatch, pii_service)
    with pytest.raises(PiiRedactionDenied):
        await make_pii(FakeLanguageClient(fail_with=RuntimeError(f"{SSN} {EMAIL}"))).redact_text(RAW_TEXT)
    assert recorder.records, "the denial was not logged"
    assert not any(canary in recorder.text() for canary in CANARIES)


# ============================================================================================ segments
async def test_segments_are_redacted_in_order_with_whitelisted_speakers() -> None:
    service = make_pii()
    segments = await service.redact_segments(
        [
            {"text": f"hello {NAME}", "speaker": "client", "start_time": 1, "end_time": 2, "confidence": 0.9},
            {"text": f"mail {EMAIL}", "speaker": NAME, "segment_id": "x"},
            {"text": "plain words here", "speaker": "advisor"},
        ]
    )
    assert [segment.speaker for segment in segments] == ["client", "unknown", "advisor"]
    assert segments[1].segment_id == "x" and segments[0].segment_id == "seg-0"
    assert all(isinstance(segment, RedactedSegment) for segment in segments)
    public = [segment.to_public_dict() for segment in segments]
    assert not any(canary in repr(public) for canary in CANARIES)
    joined = join_segments(segments)
    assert "[client]:" in joined.text and NAME not in joined.text


async def test_segment_redaction_is_all_or_nothing() -> None:
    service = make_pii(FakeLanguageClient(fail_with=RuntimeError("x")))
    with pytest.raises(PiiRedactionDenied):
        await service.redact_segments([{"text": "first"}, {"text": "second"}])


# ==================================================================================== structural guard
def test_only_the_privacy_modules_can_issue_redacted_text() -> None:
    """Static pin: nothing else may reference the issuer, so ``RedactedText`` provenance cannot be forged."""
    allowed = {"redacted.py", "pii_service.py"}
    offenders = []
    for path in sorted(APP_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if ("issue_redacted_text" in text or "_ISSUER" in text) and path.name not in allowed:
            offenders.append(str(path.relative_to(APP_DIR)))
    assert offenders == []
