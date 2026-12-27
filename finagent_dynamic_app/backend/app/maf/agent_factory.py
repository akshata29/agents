"""Native Microsoft Agent Framework agent factory for financial research agents."""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from inspect import isawaitable
from typing import Any, Dict, Optional

import structlog
from agent_framework import Agent

from accelerator_common.foundry.client_factory import FoundryRuntimeFactory
from accelerator_common.foundry.models import ModelAliasResolver, ModelRole
from accelerator_common.identity.credentials import build_credential

from ..infra.settings import Settings

logger = structlog.get_logger(__name__)

# P02-T02: the legacy APIM header-injection monkey patch, the APIM subscription-key transport, the
# client-secret credential and remote agent-version synchronisation were removed (the pre-cutover
# source stays in git history). Every chat client is now built by
# ``accelerator_common.FoundryRuntimeFactory``: keyless credential, APIM AI
# gateway (``via_apim=True``), factory-managed ``x-model-role`` header and stateless ``store=False``.
# Capability (no ``temperature`` for reasoning-class models) is decided inside the factory's
# ``default_options`` via ``model_params.is_reasoning_model`` / ``ModelAliasResolver``.


@dataclass(slots=True)
class AgentDefinition:
    """Metadata describing a native MAF chat agent archetype."""

    type_name: str
    system_prompt: str
    description: str
    tags: tuple[str, ...] = field(default_factory=tuple)
    defaults: Dict[str, Any] = field(default_factory=dict)
    azure_name: Optional[str] = None
    model_deployment_name: Optional[str] = None
    # Logical model role (planner/specialist/synthesizer/fast/router) resolved from Settings.
    model_role: Optional[str] = None


class MAFAgentFactory:
    """Factory that provides GA MAF ``Agent`` instances and role-bound chat clients."""

    def __init__(
        self,
        settings: Settings,
        *,
        chat_client: Optional[Any] = None,
        runtime: Optional[FoundryRuntimeFactory] = None,
        credential: Optional[Any] = None,
    ) -> None:
        self._settings = settings
        self._credential = credential
        self._owns_credential = False
        self._runtime = runtime
        self._injected_client = chat_client
        self._registry: Dict[str, AgentDefinition] = {}
        self._agent_clients: Dict[str, Any] = {}
        self._agent_models: Dict[str, str] = {}
        self._prepared = False
        self._register_default_agents()
        logger.info("Financial MAF agent factory initialised", available=list(self._registry))

    # ------------------------------------------------------------------ runtime wiring
    @property
    def via_apim(self) -> bool:
        return bool((self._settings.apim_gateway_url or "").strip())

    def _build_runtime(self) -> FoundryRuntimeFactory:
        settings = self._settings
        if not self.via_apim and not settings.azure_ai_project_endpoint:
            raise ValueError(
                "Foundry configuration missing. Set APIM_GATEWAY_URL (+ APIM_AUDIENCE_SCOPE) or AZURE_AI_PROJECT_ENDPOINT."
            )
        if self._credential is None:
            # Keyless only: managed identity / developer login. No client secret or API key is read.
            self._credential = build_credential(client_id=settings.azure_client_id)
            self._owns_credential = True
        resolver = ModelAliasResolver(
            {
                "MODEL_PLANNER": settings.model_planner,
                "MODEL_SPECIALIST": settings.model_specialist,
                "MODEL_SYNTHESIZER": settings.model_synthesizer,
                "MODEL_FAST": settings.model_fast,
                "MODEL_ROUTER": settings.model_router,
            }
        )
        return FoundryRuntimeFactory(
            project_endpoint=settings.azure_ai_project_endpoint,
            credential=self._credential,
            resolver=resolver,
            apim_gateway_url=settings.apim_gateway_url,
            apim_audience_scope=settings.resolved_apim_audience_scope() if self.via_apim else None,
            tenant_id=settings.azure_tenant_id,
        )

    @property
    def runtime(self) -> FoundryRuntimeFactory:
        if self._runtime is None:
            self._runtime = self._build_runtime()
        return self._runtime

    def _role_for(self, definition: AgentDefinition) -> ModelRole:
        return ModelRole.coerce(definition.model_role or "specialist")

    def _client_for(self, definition: AgentDefinition) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        return self.runtime.create_chat_client(self._role_for(definition), via_apim=self.via_apim)

    def _register_default_agents(self) -> None:
        """Register the core agent archetypes used across the financial workflows."""
        self.register_agent_type(
            AgentDefinition(
                type_name="planner",
                description="Leads research planning and orchestrates agent collaboration",
                system_prompt=(
                    "You are the lead financial research planner. Analyse objectives, determine"
                    " the required research tracks (company profile, SEC filings, earnings,"
                    " fundamentals, technicals, forecasts, summaries, reports) and produce"
                    " an execution plan tailored to the user's goals."
                ),
                tags=("planning", "financial", "strategy"),
                azure_name="financial-planner-agent",
                model_role="planner",
            )
        )

        self.register_agent_type(
            AgentDefinition(
                type_name="company",
                description="Provides company intelligence using finance data providers",
                system_prompt=(
                    "You are a company intelligence specialist using market data, profile"
                    " information, and news to describe the business, key metrics, and"
                    " current catalysts."
                ),
                tags=("company", "profile"),
                defaults={"temperature": 0.3},
                azure_name="financial-company-agent",
                model_role="specialist",
            )
        )

        self.register_agent_type(
            AgentDefinition(
                type_name="sec",
                description="Analyses SEC filings and regulatory documents",
                system_prompt=(
                    "You are an SEC filings expert. Extract material information, risk factors,"
                    " forward-looking statements, and compliance issues from regulatory filings."
                ),
                tags=("sec", "regulation"),
                azure_name="financial-sec-agent",
                model_role="specialist",
            )
        )

        self.register_agent_type(
            AgentDefinition(
                type_name="earnings",
                description="Reviews earnings transcripts and quarterly performance",
                system_prompt=(
                    "You specialise in earnings events. Analyse transcripts, guidance,"
                    " revenue drivers, and management commentary to surface key takeaways."
                ),
                tags=("earnings", "transcripts"),
                defaults={"temperature": 0.25},
                azure_name="financial-earnings-agent",
                model_role="specialist",
            )
        )

        self.register_agent_type(
            AgentDefinition(
                type_name="fundamentals",
                description="Performs fundamental financial analysis",
                system_prompt=(
                    "You are a fundamental analyst who evaluates financial statements,"
                    " ratio trends, liquidity, profitability, and valuation context."
                ),
                tags=("fundamentals", "valuation"),
                defaults={"temperature": 0.2},
                azure_name="financial-fundamentals-agent",
                model_role="specialist",
            )
        )

        self.register_agent_type(
            AgentDefinition(
                type_name="technicals",
                description="Conducts technical price analysis",
                system_prompt=(
                    "You focus on technical analysis using price action, indicators,"
                    " chart patterns, and momentum signals to describe trends and setups."
                ),
                tags=("technicals", "charting"),
                defaults={"temperature": 0.2},
                azure_name="financial-technicals-agent",
                model_role="specialist",
            )
        )

        self.register_agent_type(
            AgentDefinition(
                type_name="forecaster",
                description="Produces forecasts and scenario analysis",
                system_prompt=(
                    "You create forward-looking forecasts by combining fundamental, technical,"
                    " and sentiment signals. Provide base, bull, and bear scenarios when helpful."
                ),
                tags=("forecasting", "scenarios"),
                azure_name="financial-forecaster-agent",
                model_role="synthesizer",
            )
        )

        self.register_agent_type(
            AgentDefinition(
                type_name="summarizer",
                description="Synthesises research into concise narratives",
                system_prompt=(
                    "You summarise financial research for specific audiences, balancing context,"
                    " opportunities, risks, and recommendations. Tailor tone to the requested persona."
                ),
                tags=("summary", "persona"),
                defaults={"temperature": 0.2},
                azure_name="financial-summarizer-agent",
                model_role="synthesizer",
            )
        )

        self.register_agent_type(
            AgentDefinition(
                type_name="report",
                description="Creates structured research reports",
                system_prompt=(
                    "You compile multi-agent findings into structured reports with sections such"
                    " as investment thesis, financial highlights, risk considerations, and next steps."
                ),
                tags=("reporting", "synthesis"),
                defaults={"temperature": 0.4},
                azure_name="financial-report-agent",
                model_role="synthesizer",
            )
        )

        self.register_agent_type(
            AgentDefinition(
                type_name="ticker_extraction",
                description="Extracts U.S. stock ticker symbols from text",
                system_prompt=(
                    "You are an expert financial analyst specializing in identifying stock ticker symbols. "
                    "Your task is to extract the U.S. stock ticker symbol from user queries about companies or stocks.\n\n"
                    "Key Rules:\n"
                    "1. Return ONLY the ticker symbol in uppercase (e.g., AAPL, TSLA, MSFT)\n"
                    "2. If the text mentions a company name, return its corresponding ticker symbol\n"
                    "3. If the text already contains a ticker symbol, return that ticker\n"
                    "4. If NO company or ticker is mentioned, return exactly 'NONE'\n"
                    "5. Never include explanations, just the ticker or 'NONE'\n\n"
                    "Examples:\n"
                    "- 'Tesla' → TSLA\n"
                    "- 'Apple Inc.' → AAPL\n"
                    "- 'Microsoft Corporation' → MSFT\n"
                    "- 'NVDA stock analysis' → NVDA\n"
                    "- 'Analyze GOOGL performance' → GOOGL\n"
                    "- 'Amazon forecast' → AMZN\n"
                    "- 'Meta Platforms' → META\n"
                    "- 'Alphabet' → GOOGL\n"
                    "- 'JPMorgan Chase' → JPM\n"
                    "- 'What is the weather?' → NONE"
                ),
                tags=("extraction", "ticker"),
                defaults={"temperature": 0.0},
                azure_name="financial-ticker-extraction-agent",
                model_role="fast",
            )
        )

    def register_agent_type(self, definition: AgentDefinition) -> None:
        """Register or update an agent archetype."""
        self._registry[definition.type_name] = definition
        logger.debug("Registered financial agent type", type=definition.type_name)

    def list_agent_types(self) -> list[AgentDefinition]:
        """Return the registered agent definitions."""
        return list(self._registry.values())

    def get_definition(self, agent_type: str) -> AgentDefinition:
        """Retrieve an agent definition by type."""
        if agent_type not in self._registry:
            raise KeyError(f"Unknown agent type: {agent_type}")
        return self._registry[agent_type]

    def create_chat_agent(
        self,
        agent_type: str,
        *,
        name: Optional[str] = None,
        overrides: Optional[Dict[str, Any]] = None,
    ) -> Agent:
        """Instantiate a GA ``Agent`` (stateless, role-bound) for the specified archetype."""
        if not self._prepared:
            raise RuntimeError("MAFAgentFactory.prepare() must be awaited before creating chat agents.")
        definition = self.get_definition(agent_type)
        config = {**definition.defaults}
        if overrides:
            config.update(overrides)
        agent_name = name or definition.azure_name or agent_type
        logger.info("Creating financial MAF agent", agent_type=agent_type, agent_name=agent_name)
        return self.runtime.build_agent(
            self._role_for(definition),
            name=agent_name,
            instructions=definition.system_prompt,
            via_apim=self.via_apim,
            client=self.get_agent_client(agent_type),
            **config,
        )

    @property
    def chat_client(self) -> Any:
        """Planner-role chat client for advanced consumers."""
        return self._injected_client or self._agent_clients.get("planner")

    def get_agent_client(self, agent_type: str) -> Any:
        """Role-bound keyless chat client for a specific agent type."""
        if not self._prepared:
            raise RuntimeError("MAFAgentFactory.prepare() must be awaited before accessing agent clients.")
        if agent_type not in self._agent_clients:
            raise KeyError(f"Unknown agent type '{agent_type}'")
        return self._agent_clients[agent_type]

    def get_agent_model(self, agent_type: str) -> str:
        """Return the model deployment alias associated with an agent type."""
        if not self._prepared:
            raise RuntimeError("MAFAgentFactory.prepare() must be awaited before accessing agent models.")
        if agent_type not in self._agent_models:
            raise KeyError(f"Unknown agent type '{agent_type}'")
        return self._agent_models[agent_type]

    async def prepare(self) -> None:
        """Build role-bound clients. Application bootstrap owns observability."""
        if self._prepared:
            return
        for definition in self.list_agent_types():
            role = self._role_for(definition)
            self._agent_clients[definition.type_name] = self._client_for(definition)
            self._agent_models[definition.type_name] = (
                definition.model_deployment_name or getattr(self._settings, f"model_{role.value}", role.value)
            )
        self._prepared = True

    async def close(self) -> None:
        """Release clients; closes the credential only when this factory created it."""
        async def close_resource(resource: Any) -> None:
            closer = getattr(resource, "close", None)
            if callable(closer):
                result = closer()
                if isawaitable(result):
                    await result

        async with AsyncExitStack() as cleanup:
            if self._owns_credential and self._credential is not None:
                cleanup.push_async_callback(close_resource, self._credential)
            seen: set[int] = set()
            clients = list(self._agent_clients.values()) + ([self._injected_client] if self._injected_client else [])
            for client in clients:
                if client is not None and id(client) not in seen:
                    seen.add(id(client))
                    cleanup.push_async_callback(close_resource, client)
