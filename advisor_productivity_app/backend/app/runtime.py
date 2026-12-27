"""Advisor runtime: the keyless services every request shares (P02-T04).

One :class:`AdvisorRuntime` is built in the FastAPI lifespan and handed to the routers through :func:`get_runtime`.
It owns:

* the two Microsoft Entra credentials (a synchronous one for the Speech SDK and the Foundry factory, an asynchronous
  one for the Language and Cosmos clients) - ``DefaultAzureCredential`` chains with the environment credential
  excluded, so there is no client secret, key or connection string anywhere;
* :class:`~app.llm.AdvisorLLM` (shared ``FoundryRuntimeFactory`` -> APIM AI gateway);
* :class:`~app.privacy.pii_service.PiiRedactionService` (managed Azure AI Language PII; always present, and explicitly
  *unavailable* - never silently permissive - when it is not configured);
* the optional :class:`~app.persistence.advisor_repository.AdvisorSessionRepository` over the shared ``CosmosStore``;
* the Speech agent and the lazily built analysis agents.

A service that is not configured does not stop the application from starting: the feature that needs it answers with an
explicit, content-free denial (:class:`ServiceUnavailable` / ``PiiRedactionDenied`` / ``SpeechNotConfigured``) and nothing
is substituted for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from typing import Any, Dict, Optional

import structlog
from accelerator_common.identity.credentials import build_async_credential, build_credential
from accelerator_common.persistence import CosmosStore
from fastapi import HTTPException

from .agents.entity_pii_agent import EntityPIIAgent
from .agents.planner_agent import PlannerAgent
from .agents.recommendation_agent import InvestmentRecommendationAgent
from .agents.sentiment_agent import InvestmentSentimentAgent
from .agents.speech_transcription_agent import SpeechNotConfigured, SpeechTranscriptionAgent
from .agents.summarization_agent import InvestmentSummarizationAgent
from .llm import AdvisorConfigError, AdvisorLLM
from .persistence.advisor_repository import AdvisorSessionRepository
from .privacy.pii_service import PiiRedactionService
from .privacy.redacted import REASON_AUTH, REASON_SERVICE_ERROR

logger = structlog.get_logger(__name__)


class ServiceUnavailable(RuntimeError):
    """A required service is not configured or failed to initialise. ``reason`` is a content-free code."""

    def __init__(self, service: str, reason: str) -> None:
        super().__init__(f"{service}: {reason}")
        self.service = service
        self.reason = reason


async def _aclose(obj: Any) -> None:
    for name in ("aclose", "close"):
        fn = getattr(obj, name, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                result = fn()
                if inspect.isawaitable(result):
                    await result
            return


class AdvisorRuntime:
    """Holder for the shared services. Construct with :meth:`create` in production; directly in tests."""

    def __init__(
        self,
        settings: Any,
        *,
        pii: PiiRedactionService,
        llm: Optional[AdvisorLLM] = None,
        llm_error: Optional[str] = None,
        repository: Optional[AdvisorSessionRepository] = None,
        store: Optional[CosmosStore] = None,
        speech: Optional[SpeechTranscriptionAgent] = None,
        speech_error: Optional[str] = None,
        sync_credential: Any = None,
        async_credential: Any = None,
    ) -> None:
        self.settings = settings
        self.pii = pii
        self.llm = llm
        self.llm_error = llm_error
        self.repository = repository
        self._store = store
        self._speech = speech
        self._speech_error = speech_error
        self._sync_credential = sync_credential
        self._async_credential = async_credential
        self._sentiment: Optional[InvestmentSentimentAgent] = None
        self._entity: Optional[EntityPIIAgent] = None
        self._summary: Optional[InvestmentSummarizationAgent] = None
        self._recommendation: Optional[InvestmentRecommendationAgent] = None
        self._planner: Optional[PlannerAgent] = None

    # ------------------------------------------------------------------------------------------ construction
    @classmethod
    async def create(cls, settings: Any) -> "AdvisorRuntime":
        """Build every shared client from keyless settings. Missing pieces become explicit denials, not fallbacks."""
        sync_credential: Any = None
        async_credential: Any = None
        try:
            sync_credential = build_credential(client_id=settings.azure_client_id)
            async_credential = build_async_credential(client_id=settings.azure_client_id)
        except Exception as exc:  # noqa: BLE001 - reported through /health, never with the exception text
            logger.error("advisor.credential_unavailable", error_type=type(exc).__name__)

        # Models: GA agents over the shared factory (Entra -> APIM AI gateway)
        llm: Optional[AdvisorLLM] = None
        llm_error: Optional[str] = None
        if sync_credential is None:
            llm_error = REASON_AUTH
        else:
            try:
                llm = AdvisorLLM.from_settings(settings, credential=sync_credential)
            except AdvisorConfigError:
                llm_error = "model_not_configured"
            except Exception as exc:  # noqa: BLE001
                llm_error = "model_init_failed"
                logger.error("advisor.model_init_failed", error_type=type(exc).__name__)

        # Managed PII redaction (explicitly unavailable, never permissive, when it cannot be built)
        try:
            pii = PiiRedactionService.from_settings(settings, async_credential)
        except Exception as exc:  # noqa: BLE001
            logger.error("advisor.pii_init_failed", error_type=type(exc).__name__)
            pii = PiiRedactionService(
                None,
                allow_local_dev_fallback=bool(getattr(settings, "pii_allow_local_dev_fallback", False)),
                unavailable_reason=REASON_SERVICE_ERROR,
            )

        # State: keyless Cosmos through the shared store (the container is provisioned by infrastructure)
        repository: Optional[AdvisorSessionRepository] = None
        store: Optional[CosmosStore] = None
        if settings.cosmos_endpoint and async_credential is not None:
            try:
                store = CosmosStore(settings.cosmos_endpoint, settings.state_database, async_credential)
                await store.open()  # builds the client only; no network call and no resource creation
                repository = AdvisorSessionRepository(
                    store,
                    settings.state_container,
                    require_managed_redaction=settings.is_production_like,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("advisor.state_init_failed", error_type=type(exc).__name__)
                repository, store = None, None
        else:
            logger.warning("advisor.state_not_configured", detail="COSMOS_ENDPOINT is not set; history is unavailable")

        # Speech: keyless Entra token credential (built off the event loop: it imports the native SDK)
        speech: Optional[SpeechTranscriptionAgent] = None
        speech_error: Optional[str] = None
        try:
            speech = await asyncio.to_thread(SpeechTranscriptionAgent, settings, sync_credential)
        except SpeechNotConfigured as exc:
            speech_error = exc.reason
            logger.warning("advisor.speech_unavailable", reason=exc.reason)
        except Exception as exc:  # noqa: BLE001
            speech_error = "speech_init_failed"
            logger.error("advisor.speech_init_failed", error_type=type(exc).__name__)

        logger.info(
            "advisor.runtime_ready",
            model_ready=llm is not None,
            via_apim=bool(llm.via_apim) if llm is not None else False,
            pii=pii.status.mode,
            persistence=repository is not None,
            speech=speech is not None,
        )
        return cls(
            settings,
            pii=pii,
            llm=llm,
            llm_error=llm_error,
            repository=repository,
            store=store,
            speech=speech,
            speech_error=speech_error,
            sync_credential=sync_credential,
            async_credential=async_credential,
        )

    # ------------------------------------------------------------------------------------------ agents
    def _require_llm(self) -> AdvisorLLM:
        if self.llm is None:
            raise ServiceUnavailable("model", self.llm_error or "model_not_configured")
        return self.llm

    @property
    def sentiment(self) -> InvestmentSentimentAgent:
        if self._sentiment is None:
            self._sentiment = InvestmentSentimentAgent(self.settings, self._require_llm())
        return self._sentiment

    @property
    def entity(self) -> EntityPIIAgent:
        # Built even without a model: PII detection/redaction and ticker scanning never use one. Entity extraction
        # without a model raises ``AdvisorConfigError`` (an explicit 503 ``model_unavailable``).
        if self._entity is None:
            self._entity = EntityPIIAgent(self.settings, self.llm, self.pii)
        return self._entity

    @property
    def summary(self) -> InvestmentSummarizationAgent:
        if self._summary is None:
            self._summary = InvestmentSummarizationAgent(self.settings, self._require_llm())
        return self._summary

    @property
    def recommendation(self) -> InvestmentRecommendationAgent:
        # Built even without a model: the missing-profile abstention is deterministic and needs no model call, so the
        # advisor can still be told which profile facts are missing. A model call without a model raises
        # ``AdvisorConfigError`` (mapped to an explicit 503 ``model_unavailable``).
        if self._recommendation is None:
            self._recommendation = InvestmentRecommendationAgent(self.settings, self.llm)
        return self._recommendation

    @property
    def planner(self) -> PlannerAgent:
        if self._planner is None:
            self._planner = PlannerAgent(self.settings)
        return self._planner

    @property
    def speech(self) -> SpeechTranscriptionAgent:
        if self._speech is None:
            raise SpeechNotConfigured(self._speech_error or "speech_not_configured")
        return self._speech

    # ------------------------------------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        """Content-free readiness for ``/health`` and ``/api/config`` (no endpoints, ids, tokens or text)."""
        settings = self.settings
        pii = self.pii.status
        return {
            "model": {
                "ready": self.llm is not None,
                "via_apim": bool(self.llm.via_apim) if self.llm is not None else bool(settings.via_apim),
                "reason": None if self.llm is not None else (self.llm_error or "model_not_configured"),
            },
            "pii_redaction": pii.to_dict(),
            "speech": {
                "ready": self._speech is not None,
                "auth": "microsoft_entra_token_credential",
                "reason": None if self._speech is not None else (self._speech_error or "speech_not_configured"),
            },
            "persistence": {"ready": self.repository is not None},
            "compliance": {
                "compliance_mode": bool(settings.compliance_mode_enabled),
                "recommendation_approval_required": bool(settings.approval_required),
            },
        }

    # ------------------------------------------------------------------------------------------ lifecycle
    async def close(self) -> None:
        """Release clients and credentials. Each step is independent so one failure cannot leak the others."""

        async def _step(name: str, closer: Any) -> None:
            try:
                await closer()
            except Exception as exc:  # noqa: BLE001
                logger.warning("advisor.shutdown_step_failed", step=name, error_type=type(exc).__name__)

        await _step("pii", self.pii.aclose)
        if self.llm is not None:
            await _step("llm", self.llm.close)
        if self._store is not None:
            await _step("store", self._store.close)
        if self._async_credential is not None:
            await _step("async_credential", lambda: _aclose(self._async_credential))
        if self._sync_credential is not None:
            await _step("sync_credential", lambda: _aclose(self._sync_credential))
        self._async_credential = self._sync_credential = self._store = None
        self.repository = None


# ---------------------------------------------------------------------------------------------- process holder
_runtime: Optional[AdvisorRuntime] = None


def set_runtime(runtime: Optional[AdvisorRuntime]) -> None:
    """Install (or clear) the process-wide runtime. Called from the lifespan and from tests."""
    global _runtime
    _runtime = runtime


def peek_runtime() -> Optional[AdvisorRuntime]:
    """The runtime if one is installed (for code that can degrade, such as the health endpoint)."""
    return _runtime


def get_runtime() -> AdvisorRuntime:
    """FastAPI dependency: the shared runtime, or an explicit 503 while the service is starting/shutting down."""
    if _runtime is None:
        raise HTTPException(status_code=503, detail={"error": "service_not_ready"})
    return _runtime


__all__ = [
    "AdvisorRuntime",
    "ServiceUnavailable",
    "get_runtime",
    "peek_runtime",
    "set_runtime",
]
