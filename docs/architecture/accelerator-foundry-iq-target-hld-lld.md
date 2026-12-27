<!-- markdownlint-disable-file -->
# Target Azure & Microsoft Foundry v2 Architecture (HLD / LLD) — Multi-Accelerator MAF 1.28, IQ Layer & AI Gateway Upgrade

| Metadata | Value |
|---|---|
| **Document Status** | Target Architecture Baseline (`documentation-supported`; pre-IaC handoff) |
| **Date / Verified On** | `2026-12-16` |
| **Authoring Role** | `Squad Azure Architect` (read-only design; zero Bicep/Terraform source or live cloud mutation) |
| **Squad Run / Root** | `<environment-id>` · `.copilot-tracking/squad` |
| **Active Packs** | `foundry`, `fabric`, `m365-copilot` (external APM pack skill installs `declined`) |
| **MCP Capability Trace** | `architecture-docs`: `used: microsoft-learn MCP` + AVM MCR catalog · `diagram-rendering`: `used: Mermaid in repository markdown` (fallback) |
| **Landing Zone Pattern** | `ALZ Hub-Spoke` (Application Landing Zone Spoke compatible with `Enterprise-Scale Connected`) |
| **Primary Upstream Inputs** | `.copilot-tracking/research/2026-12-16/2026-12-16-accelerator-maf-iq-foundry-upgrade-research.md` (`EC-01`–`EC-37`), `subagents/L2-iq-layer-research.md`, `subagents/L3-foundry-platform-research.md`, `.copilot-tracking/plans/2026-12-16-maf-sdk-modernization-blueprint.md` |
| **Downstream Consumers** | `Squad IaC Author` (`infra/`), `Squad Implementor` (`accelerator_common` & app code), `ADR Creator`, `System Architecture Reviewer`, `Security Planner`, `Squad Cost Manager`, `Squad Observability Planner`, `Squad Deployer` |

> **Responsible-Use & Compliance Notice:** This architecture translates engineering controls for regulated Financial Services / Wealth workloads into Azure and Microsoft Foundry platform primitives. It is engineering design guidance, not legal advice or formal SEC/FINRA regulatory certification (`EC-37`). Human-in-the-loop (HITL) gates, preview opt-in decisions (`D1`), and external compliance-boundary approvals (`D2`) remain customer-owned gates.

---

## 1. Confirmed Architectural Decisions & Scope

| Decision Key | Confirmed Option | Architectural Realization |
|---|---|---|
| **Release & Model Posture** | `ga_core_plus_flagged_preview` | Core production topology uses **GA** Azure & Foundry capabilities (`agent-framework-core==1.28.0`, `agent-framework-foundry>=2.1.0,<3`, `azure-ai-projects>=2.12.0,<3`, Foundry Project v2 Responses API, APIM `llm-*` policies, Foundry IQ `2026-10-01` REST, Entra Agent ID, Application Insights OTLP). Preview/RC features (MAF Hosted Agent packages `1.0.0rc1`, Auto Model Router, Agent Guardrails, Task Adherence/Intent Resolution evaluators, `WorkIQ` `retrieve`/`work_iq_preview`, `FabricIQ` ontology/Foundry tool, A2A) are isolated behind optional extras and `FEATURE_*` flags (`false` by default). Hard-coded retiring models (`o1`, `gpt-4o`, `gpt-4.1-mini`) are replaced by role-based GPT-5.x (`gpt-5.6-sol`, `gpt-5.4`, `gpt-5.4-mini` / `gpt-5.6-luna`) and optional `model-router` (`2025-11-18`) deployments. |
| **Microsoft IQ Layer** | `flagged_with_fallbacks` | Pluggable IQ adapters in `accelerator_common.iq` with strict data-boundary controls and non-IQ fallbacks: **`FoundryIQ`** (Azure AI Search Knowledge Bases `2026-10-01` GA; fallback: local Doc Intelligence markdown / FMP), **`WebIQ`** (`api.microsoft.ai` GA; fallback: Tavily), **`WorkIQ`** (`workiq.svc.cloud.microsoft/mcp` delegated-only OBO; disabled when `FEATURE_WORK_IQ=false`), and **`FabricIQ`** (Fabric Data Agent GA / Ontology Preview via OBO; disabled when `FEATURE_FABRIC_IQ=false`). |
| **Shared Foundation** | `extract_accelerator_common` | Shared internal Python package `accelerator_common/` consumed by `finagent_dynamic_app`, `deep_research_app`, `advisor_productivity_app`, and `patterns/`, centralizing keyless `DefaultAzureCredential`/UAMI factories, `FoundryRuntimeFactory`, `ModelAliasResolver`, `CosmosMemoryStore`, `CosmosCheckpointStorage`, `CosmosApprovalAuditStore`, OTel setup, MCP 2.x Streamable HTTP client/auth, and IQ adapters. |
| **Compute & Agent Hosting** | `hybrid_app_plus_hosted_agents` | Retain **Azure Container Apps** shells for FastAPI + React UIs, Web PubSub (`finagent_dynamic_app`), Streamable HTTP Yahoo Finance MCP (`finagent_dynamic_app`), M365 Agents SDK channel host (`finagent_dynamic_app/m365`), Blob + Document Intelligence ingestion (`deep_research_app`), and low-latency WebSocket Speech + Language PII (`advisor_productivity_app`), while adding **Foundry Hosted Agents** (`ResponsesHostServer` on port `8088`, `/readiness`, private ACR image, dedicated Entra Agent ID) as opt-in (`FEATURE_HOSTED_AGENTS=true`) runtimes for `finagent_dynamic_app` and `deep_research_app`. |

---

## 2. High-Level Design (HLD) — Mermaid Diagrams

### 2.1 Unified Platform Foundation & Azure Landing Zone Topology

The workload deploys into a dedicated **AI Application Landing Zone Subscription** (`ALZ Hub-Spoke`), peered to the enterprise Platform Connectivity Hub (Firewall/DNS/ExpressRoute) and governed by Management Group policy. All Azure PaaS data planes disable public network access (`publicNetworkAccess: 'Disabled'`) and project Private Endpoints into `snet-pe` (`10.20.4.0/24` — deliberately avoiding `192.168.0.0/24`, which collides with Foundry Hosted Agent sandbox internal routing per `L3-W49`).

```mermaid
flowchart TB
    subgraph External["External Users, Channels & Cross-Boundary SaaS (Outside Azure VNet)"]
        Users["Advisors, Analysts & Web Clients<br/>(HTTPS / WSS)"]
        TeamsM365["Microsoft Teams & M365 Copilot<br/>(Bot Framework / Activity Protocol)"]
        WorkIQSaaS["Microsoft Work IQ<br/>(workiq.svc.cloud.microsoft/mcp)<br/>[M365 Tenant Boundary - Delegated OBO]"]
        FabricSaaS["Microsoft Fabric IQ / OneLake<br/>(Data Agent MCP & Ontology)<br/>[Fabric Capacity F2+/P1+ - OBO]"]
        WebIQSaaS["Microsoft Web IQ<br/>(api.microsoft.ai/v3)<br/>[External Web Boundary - App-Only Entra]"]
        FallbackAPIs["Optional Non-IQ Fallbacks<br/>(FMP API / Tavily / Yahoo Finance)"]
    end

    subgraph Tenant["Microsoft Entra ID Tenant (Identity Perimeter)"]
        EntraUsers["Entra User Identities<br/>(EasyAuth + OBO User Assertions)"]
        UAMIs["Per-Workload User-Assigned MIs<br/>(uami-apim, uami-finagent, uami-research, uami-advisor, uami-mcp)"]
        EntraAgentID["Entra Agent IDs (GA)<br/>(Blueprint + Federated Agent SP per Hosted Agent)"]
    end

    subgraph ALZ["Enterprise-Scale Management Group Hierarchy"]
        subgraph SubConn["Platform Connectivity Subscription (Hub)"]
            HubVNet["vnet-hub (10.10.0.0/16)<br/>Azure Firewall + Private DNS Resolver + Bastion"]
        end

        subgraph SubMgmt["Platform Management Subscription"]
            LAW["Log Analytics Workspace<br/>(law-accel-prod)"]
        end

        subgraph SubApp["AI Application Landing Zone Subscription (Spoke: vnet-ai-spoke 10.20.0.0/16)"]
            subgraph SnetACA["snet-aca (10.20.0.0/23) — Container Apps Environment (cae-accel)"]
                CAFin["ca-finagent-app<br/>(FastAPI + React + accelerator_common)"]
                CAMCP["ca-finagent-mcp-yahoo<br/>(MCP 2.x Streamable HTTP /mcp)"]
                CAM365["ca-finagent-m365-host<br/>(M365 Agents SDK aiohttp)"]
                CAResearch["ca-deepresearch-app<br/>(FastAPI + React + Checkpointed Workflow)"]
                CAAdvisor["ca-advisor-app<br/>(FastAPI + React + Real-Time Audio WS)"]
            end

            subgraph SnetAPIM["snet-apim (10.20.2.0/26) — AI Gateway Tier"]
                APIM["Azure API Management (Standard v2 / Premium v2)<br/>/foundry/openai/v1/* | /foundry/api/projects/* | /mcp/*<br/>Policies: validate-jwt, llm-content-safety, llm-semantic-cache, llm-token-limit, llm-emit-token-metric"]
            end

            subgraph SnetAgents["snet-foundry-agents (10.20.3.0/24) — Delegated: Microsoft.App/environments"]
                HostedFin["Foundry Hosted Agents (Opt-In GA Service / RC SDK)<br/>finagent Planner & Specialists<br/>(ResponsesHostServer :8088 /readiness)"]
                HostedRes["Foundry Hosted Agent (Opt-In GA Service / RC SDK)<br/>deep_research Workflow Host<br/>(ResponsesHostServer :8088 /readiness)"]
            end

            subgraph SnetPE["snet-pe (10.20.4.0/24) — Private Endpoints & Private DNS Zones"]
                FoundryPri["Microsoft Foundry v2 Primary (AIServices + Project v2)<br/>GPT-5.6-sol | GPT-5.4 | GPT-5.4-mini | text-embedding-3-large | model-router<br/>Cloud Eval + Tracing + Capability Hosts"]
                FoundrySec["Microsoft Foundry v2 Secondary (Failover Region)<br/>Priority-2 Model Inference Pool Target"]
                ContentSafety["Azure AI Content Safety<br/>(Prompt Shield + 4-Harm Categories + Blocklists)"]
                Redis["Azure Managed Redis (RediSearch)<br/>(APIM Semantic Cache Store)"]
                SearchIQ["Foundry IQ (Azure AI Search Basic+/S1+)<br/>Knowledge Bases 2026-10-01 GA + Query ACLs"]
                Cosmos["Azure Cosmos DB for NoSQL (>=4,000 RU/s)<br/>DB 1: enterprise_memory (Foundry v2 State)<br/>DB 2: accelerator_state (Sessions, Checkpoints, HITL Audit)"]
                Storage["Azure Storage Account (ZRS, SharedKey Disabled)<br/>Foundry Agent Containers + Research Docs + IQ Corpus"]
                AIServicesDomain["Domain AI Services (AIServices / Dedicated)<br/>Azure Speech (Advisor) | AI Language PII (Advisor) | Document Intelligence (Research)"]
                WebPubSub["Azure Web PubSub (Standard S1)<br/>(FinAgent Real-Time Event Streaming)"]
                ACR["Azure Container Registry (Premium)<br/>(App Images + Private Hosted Agent Images)"]
                KV["Azure Key Vault (RBAC Mode)<br/>(3rd-Party Fallback Keys & CMKs Only)"]
            end

            AppInsights["Application Insights (Native OTLP Ingestion)<br/>(MAF GenAI Spans + Foundry Server Traces + APIM Token Metrics)"]
        end
    end

    %% Crossings & Flows
    Users ==>|"1. TLS 1.3 + Entra EasyAuth"| CAFin & CAResearch & CAAdvisor
    Users <==>|"WebSocket Stream"| WebPubSub
    TeamsM365 ==>|"Activity Protocol + SSO OBO"| CAM365
    TeamsM365 -.->|"Opt-In Direct M365 Publish (GA)"| HostedFin

    EntraUsers -.->|"JWT + OBO Assertion"| CAFin & CAResearch & CAAdvisor & CAM365
    UAMIs -.->|"Keyless Token Acquisition"| CAFin & CAResearch & CAAdvisor & CAMCP & APIM
    EntraAgentID -.->|"IDENTITY_ENDPOINT Federated Token"| HostedFin & HostedRes

    CAFin & CAResearch & CAAdvisor & CAM365 ==>|"2. Bearer JWT (/foundry/* & /mcp/*)"| APIM
    HostedFin & HostedRes ==>|"Model & MCP Calls"| APIM
    CAFin -.->|"Opt-In Responses API (:8088)"| HostedFin
    CAResearch -.->|"Opt-In Responses API (:8088)"| HostedRes

    APIM ==>|"3a. MI (https://ai.azure.com/) + Circuit Breaker"| FoundryPri
    APIM -.->|"3b. Priority-2 Failover on 429/5xx"| FoundrySec
    APIM ==>|"MI (cognitiveservices) Prompt Shield"| ContentSafety
    APIM <==>|"RediSearch Vector Lookup/Store"| Redis
    APIM ==>|"MI JWT -> Internal /mcp"| CAMCP

    CAFin & CAResearch & CAAdvisor & HostedFin & HostedRes ==>|"4. MI + x-ms-query-source-authorization"| SearchIQ
    CAFin & CAResearch & CAAdvisor & CAM365 ==>|"Keyless RBAC (State/Checkpoints/HITL Audit)"| Cosmos
    FoundryPri ==>|"BYO Capability Host State"| Cosmos & Storage & SearchIQ
    CAResearch ==>|"MI RBAC"| Storage & AIServicesDomain
    CAAdvisor ==>|"MI RBAC (Speech + PII)"| AIServicesDomain
    CAFin ==>|"MI RBAC"| WebPubSub
    ACR -.->|"Private Image Pull"| SnetACA & SnetAgents

    %% External Trust Boundary Crossings
    CAAdvisor & CAM365 -.->|"TRUST BOUNDARY: Delegated User OBO (FEATURE_WORK_IQ)"| WorkIQSaaS
    CAAdvisor & CAFin -.->|"TRUST BOUNDARY: Delegated User OBO (FEATURE_FABRIC_IQ)"| FabricSaaS
    CAResearch & CAFin -.->|"TRUST BOUNDARY: Outbound Egress via Hub FW (FEATURE_WEB_IQ)"| WebIQSaaS
    CAMCP & CAResearch -.->|"Egress via Hub FW (Fallback Mode)"| FallbackAPIs

    HubVNet <==>|"VNet Peering + Forced Egress"| SubApp
    CAFin & CAResearch & CAAdvisor & APIM & FoundryPri & HostedFin & HostedRes -.->|"OTLP Traces & Token Metrics"| AppInsights
    AppInsights --> LAW
```

---

### 2.2 Per-Accelerator Topology & Shared `accelerator_common` Wiring

This diagram shows how the three in-scope accelerators (`finagent_dynamic_app` + `m365`, `deep_research_app`, and `advisor_productivity_app`) compose `accelerator_common` over the shared Azure & Foundry v2 platform while preserving each workload's specialized services and HITL compliance boundaries.

```mermaid
flowchart LR
    subgraph SharedPkg["Repo-Root Shared Package: accelerator_common"]
        AC_ID["identity/<br/>Keyless Credential + EasyAuth"]
        AC_Foundry["foundry/<br/>FoundryRuntimeFactory + ModelAliasResolver"]
        AC_Hitl["persistence/ & hitl/<br/>CosmosMemoryStore + CosmosCheckpointStorage + CosmosApprovalAuditStore"]
        AC_MCP["mcp/<br/>StreamableHTTPMCPRegistry + JWT Verifier"]
        AC_IQ["iq/<br/>FoundryIQ | WebIQ | WorkIQ | FabricIQ Adapters (Flagged)"]
        AC_Obs["observability/<br/>configure_otel_providers() + App Insights"]
    end

    subgraph Accel1["1. finagent_dynamic_app (+ m365 Channel Host)"]
        FA_UI["React 18 SPA + @azure/web-pubsub-client"]
        FA_API["FastAPI Orchestrator<br/>WorkflowBuilder + ctx.request_info Plan/Step HITL"]
        FA_Agents["8 MAF 1.28 Agents<br/>(Company, SEC, Earnings, Fundamentals, Technicals, Forecaster, Report, Summarizer)"]
        FA_M365["m365/host (aiohttp Agents SDK 1.11)<br/>Cosmos-Backed Turn Storage"]
        FA_MCP["Yahoo Finance MCP Server<br/>(FastMCP 2.3 Streamable HTTP /mcp)"]
        FA_Hosted["Opt-In Hosted Planner/Specialists<br/>(ResponsesHostServer :8088)"]

        FA_UI <-->|"REST + Web PubSub WS"| FA_API
        FA_M365 -->|"Plan/Approval Events"| FA_API
        FA_API --> FA_Agents
        FA_API -.->|"FEATURE_HOSTED_AGENTS"| FA_Hosted
        FA_Agents & FA_Hosted -->|"Via APIM /mcp/yahoo"| FA_MCP
    end

    subgraph Accel2["2. deep_research_app"]
        DR_UI["React 18 SPA + ReactFlow Graph"]
        DR_API["FastAPI + MAF Fan-Out/Fan-In Workflow<br/>(Planner -> N Researchers -> Synthesizer -> Reviewer -> Summarizer)"]
        DR_Ingest["Ingestion Pipeline<br/>Azure Blob + Document Intelligence (Keyless)"]
        DR_Hosted["Opt-In Hosted Research Workflow<br/>(ResponsesHostServer :8088)"]

        DR_UI <-->|"REST + WS"| DR_API
        DR_API -->|"PDF/DOCX Parse"| DR_Ingest
        DR_API -.->|"FEATURE_HOSTED_AGENTS"| DR_Hosted
    end

    subgraph Accel3["3. advisor_productivity_app (App-Hosted Audio)"]
        AD_UI["React 19 Advisor Workbench"]
        AD_Audio["FastAPI Real-Time Speech Stream<br/>(Azure Speech SDK Entra Token)"]
        AD_WF["Deterministic Compliance Workflow<br/>Fan-Out [Sentiment || AI Language PII || Summary]<br/>-> Draft -> Mandatory ctx.request_info Approval Gate"]

        AD_UI <-->|"Audio WS + Approval REST"| AD_Audio
        AD_Audio --> AD_WF
    end

    subgraph PlatformTargets["Azure & IQ Backing Services"]
        P_APIM["APIM AI Gateway -> Foundry v2<br/>(GPT-5.6-sol / GPT-5.4 / Model Router)"]
        P_Cosmos["Cosmos DB<br/>(Checkpoints + Immutable HITL Audit)"]
        P_FoundryIQ["Foundry IQ (AI Search)<br/>10-K/Transcripts | Session PDFs | Compliance Playbooks"]
        P_WebIQ["Web IQ (or Tavily Fallback)<br/>News & Multi-Step Web Grounding"]
        P_WorkIQ["Work IQ MCP (Delegated OBO)<br/>Meetings, Mail, Calendar, Teams"]
        P_FabricIQ["Fabric IQ (Delegated OBO)<br/>Household / AUM / Portfolio Books"]
    end

    SharedPkg -.->|"Imported by"| FA_API & FA_M365 & DR_API & AD_WF
    FA_Agents & FA_Hosted & DR_API & DR_Hosted & AD_WF ==> P_APIM
    FA_API & FA_M365 & DR_API & AD_WF ==> P_Cosmos
    FA_Agents & DR_API & AD_WF ==>|"Fail-Closed ACL"| P_FoundryIQ
    DR_API & FA_Agents -.->|"FEATURE_WEB_IQ"| P_WebIQ
    AD_WF & FA_M365 -.->|"FEATURE_WORK_IQ (OBO)"| P_WorkIQ
    AD_WF & FA_Agents -.->|"FEATURE_FABRIC_IQ (OBO)"| P_FabricIQ
```

---

## 3. APIM AI Gateway Modernization Design

### 3.1 Diagnosis of Current Repository Regressions (`C32`–`C36`, `EC-28`)

| Artifact Examined | Defect / Regression Identified | Security, Reliability & Governance Impact |
|---|---|---|
| `astaieus-policy-updated.xml` vs. `astaieus-policy.xml` | Replaced load-balanced pool `astai-pool` with single hard-pinned backend `astaieus2`, and **commented out the entire `<llm-token-limit>` policy block**. | Single point of regional/quota failure (no `429`/`5xx` failover) and zero TPM or token-quota enforcement at the gateway. |
| `finagent_dynamic_app/backend/app/maf/agent_factory.py` (`APIMHeaderInjector`) | Monkey-patches `AzureAIClient.initialize_client` to route agent CRUD through APIM while sending all OpenAI execution traffic **directly to `*.services.ai.azure.com/api/projects/.../openai?api-version=2025-11-15-preview`**, bypassing APIM (`C32`). | 100% of runtime LLM inference bypasses APIM rate limits, token metrics, content safety, and semantic caching; couples app code to internal SDK private attributes. |
| `finagent_dynamic_app/backend/apim/policies/foundry-api-policy.xml` & `gateway.config.sample.json` | Targets retired preview RP `Microsoft.ProjectBabylon/accounts` and acquires MI token for `https://cognitiveservices.azure.com` instead of `https://ai.azure.com/`, causing `/api/projects/*` 401s and URL path collisions that motivated `APIMHeaderInjector`. | Broken Foundry v2 project routing; `namedValues` also stores `entra-agent-client-secret` (`C29`). |
| `finagent_dynamic_app/backend/apim/policies/fragments/aad-auth.xml` | Despite its name (`AAD Authorization`), only checks `context.Subscription == null` (`Missing subscription key`), enforcing static `Ocp-Apim-Subscription-Key` instead of Entra JWTs (`C30`). | Shared static gateway keys; no cryptographic caller `oid`/`appid` identity for per-tenant/per-app token accounting. |
| `aoai-api-policy.xml` & `openai-usage-streaming.xml` | Uses legacy `<azure-openai-token-limit>` with `tokens-per-minute="50000000"` and zeroes out `PromptTokens`/`CompletionTokens` whenever `isStream == true`. | Streaming Responses/Chat calls report `0` tokens; incompatible with non-AOAI Foundry models and Model Router. |

### 3.2 Target Gateway Route Architecture (Eliminating `APIMHeaderInjector`)

`APIMHeaderInjector`, `apim_agent_client.py`, and `apim_client.py` are **deleted**. APIM exposes three non-colliding API path prefixes with `subscriptionRequired: false` and Entra JWT validation:

| APIM API Name | Frontend Path Prefix | Upstream Backend / Pool | Outbound MI Audience (`resource`) | Consuming SDK / Client |
|---|---|---|---|---|
| `foundry-openai-v1` | `/foundry/openai/v1/*` | `foundry-inference-pool` (Priority 1: Primary Foundry `/openai/v1`; Priority 2: Secondary Foundry `/openai/v1`) | `https://ai.azure.com/` (or `https://cognitiveservices.azure.com/` for AOAI-only endpoints) | `FoundryChatClient` / `AsyncOpenAI(base_url="https://<apim>/foundry/openai/v1")` — no `api-version` query override needed (`L3-W74`). |
| `foundry-projects-v2` | `/foundry/api/projects/{projectName}/*` | `foundry-project-backend` (`https://<foundry-pri>.services.ai.azure.com/api/projects/{projectName}`) | `https://ai.azure.com/` | `AIProjectClient(endpoint="https://<apim>/foundry/api/projects/<proj>", credential=credential)` (`azure-ai-projects>=2.12.0`). |
| `mcp-tools-gateway` | `/mcp/{serverName}/*` (e.g. `/mcp/yahoo/mcp`) | `mcp-yahoo-backend` (`https://<ca-finagent-mcp-yahoo>.internal.<cae-domain>/mcp`) | `api://<mcp-yahoo-entra-app-id>` | `MCPStreamableHTTPTool(name="yahoo_finance", url="https://<apim>/mcp/yahoo/mcp")` (`mcp>=2.3.0`). |

### 3.3 Request/Response Policy Pipeline

```mermaid
sequenceDiagram
    autonumber
    participant App as Container App / Hosted Agent<br/>(UAMI or Entra Agent ID)
    participant APIM as APIM AI Gateway<br/>(Standard v2 / Premium v2)
    participant AACS as Azure AI Content Safety<br/>(content-safety-backend)
    participant Redis as Azure Managed Redis<br/>(RediSearch External Cache)
    participant Pool as foundry-inference-pool<br/>(Pri Foundry -> Sec Foundry)
    participant AppIns as Application Insights<br/>(AcceleratorLLM Namespace)

    App->>APIM: POST /foundry/openai/v1/responses (Bearer Entra JWT, include_usage=true)
    APIM->>APIM: 1. validate-azure-ad-token (extract appid, oid, modelRole)
    APIM->>AACS: 2. llm-content-safety (inbound: shield-prompt=true + 4 categories + blocklists)
    alt Prompt Attack or Harm >= Threshold (4)
        AACS-->>APIM: Violation Detected
        APIM-->>App: 403 Forbidden (Blocked before cache or LLM)
    end
    opt Cacheable Turn (No Bypass-Semantic-Cache header & non-OBO tool turn)
        APIM->>Redis: 3. llm-semantic-cache-lookup (score-threshold=0.05, system-assigned embeddings, vary-by tenant+app+model+aclScope)
        alt Cache Hit
            Redis-->>APIM: Cached Response
            APIM-->>App: 200 OK (Cached)
        end
    end
    APIM->>APIM: 4. rate-limit-by-key (cache-outage circuit guard)
    APIM->>APIM: 5. llm-token-limit (TPM + Daily Quota per Product/App/Deployment, estimate-prompt-tokens=true)
    APIM->>APIM: 6. llm-emit-token-metric (<=5 dimensions -> App Insights)
    APIM->>APIM: 7. authentication-managed-identity (resource="https://ai.azure.com/")
    APIM->>Pool: 8. set-backend-service (foundry-inference-pool; circuit-breaker trips on 3x 429/5xx, honors Retry-After)
    Pool-->>APIM: 200 OK / SSE Stream (GPT-5.x / Model Router)
    APIM->>AACS: 9. llm-content-safety (outbound sliding window=1000)
    opt Cacheable Turn
        APIM->>Redis: 10. llm-semantic-cache-store (duration=300s)
    end
    APIM--)AppIns: Async Token & Latency Telemetry
    APIM-->>App: Governed Response / Stream
```

### 3.4 Target Policy Specifications (Design Reference for `Squad IaC Author`)

1. **Backend Pool & Circuit Breaker (`avm/res/api-management/service/backend:0.2.2`):**
   * **Backends `foundry-pri-backend` & `foundry-sec-backend`:** Runtime URL `https://<foundry-account>.services.ai.azure.com/openai/v1`; `circuitBreaker.rules`: trip on `statusCodeRanges: [429, 500-599]`, `count: 3`, `interval: PT1M`, `tripDuration: PT1M`, `acceptRetryAfter: true` (`EC-28`, `L3-W19`).
   * **Backend Pool `foundry-inference-pool`:** `type: 'Pool'`; `foundry-pri-backend` (`priority: 1, weight: 100`), `foundry-sec-backend` (`priority: 2, weight: 100`).
   * **Auxiliary Backends:** `content-safety-backend` (`https://<aacs>.cognitiveservices.azure.com`, MI resource `https://cognitiveservices.azure.com`) and `embeddings-backend` (`https://<foundry-pri>.openai.azure.com/openai/deployments/text-embedding-3-large/embeddings`, MI resource `https://cognitiveservices.azure.com/`).
2. **Identity Requirement on APIM Instance:**
   * Configure APIM with **`SystemAssigned, UserAssigned`** identity (`EC-28`, `L3-W17`). `llm-semantic-cache-lookup` strictly requires `embeddings-backend-auth="system-assigned"`, so APIM's **System-Assigned MI** must hold `Cognitive Services OpenAI User` on the Foundry resource hosting `text-embedding-3-large`, while `uami-apim-gw` authenticates to `https://ai.azure.com/` and `content-safety-backend`.
3. **Reference Inbound / Outbound Policy Structure (`/foundry/openai/v1/*`):**

```xml
<policies>
    <inbound>
        <base />
        <!-- 1. Keyless Caller Auth: Replace static Ocp-Apim-Subscription-Key -->
        <validate-azure-ad-token tenant-id="{{entra-tenant-id}}" output-token-variable-name="caller-jwt">
            <audiences>
                <audience>api://{{apim-gateway-app-id}}</audience>
            </audiences>
        </validate-azure-ad-token>
        <set-variable name="callerAppId" value="@(((Jwt)context.Variables[&quot;caller-jwt&quot;]).Claims.GetValueOrDefault(&quot;appid&quot;, &quot;unknown&quot;))" />
        <set-variable name="accelApp" value="@(context.Request.Headers.GetValueOrDefault(&quot;x-accelerator-app&quot;, &quot;shared&quot;))" />
        <set-variable name="aclScopeHash" value="@(context.Request.Headers.GetValueOrDefault(&quot;x-acl-partition-hash&quot;, &quot;public&quot;))" />

        <!-- 2. Inbound Prompt Shield & Harm Filtering -->
        <llm-content-safety backend-id="content-safety-backend" shield-prompt="true">
            <categories output-type="EightSeverityLevels">
                <category name="Hate" threshold="4" />
                <category name="SelfHarm" threshold="4" />
                <category name="Sexual" threshold="4" />
                <category name="Violence" threshold="4" />
            </categories>
        </llm-content-safety>

        <!-- 3. Conditional Semantic Cache Lookup (Azure Managed Redis + RediSearch) -->
        <choose>
            <when condition="@(context.Request.Headers.GetValueOrDefault(&quot;x-bypass-semantic-cache&quot;, &quot;false&quot;) != &quot;true&quot;)">
                <llm-semantic-cache-lookup
                    score-threshold="0.05"
                    embeddings-backend-id="embeddings-backend"
                    embeddings-backend-auth="system-assigned"
                    ignore-system-messages="true"
                    max-message-count="10">
                    <vary-by>@((string)context.Variables[&quot;accelApp&quot;])</vary-by>
                    <vary-by>@((string)context.Variables[&quot;aclScopeHash&quot;])</vary-by>
                </llm-semantic-cache-lookup>
                <!-- Protect backend if Redis cache is degraded/miss -->
                <rate-limit-by-key calls="120" renewal-period="60" counter-key="@((string)context.Variables[&quot;callerAppId&quot;])" />
            </when>
        </choose>

        <!-- 4. Restored & Hardened Token Rate Limit + Daily Quota -->
        <llm-token-limit
            counter-key="@((string)context.Variables[&quot;accelApp&quot;] + &quot;:&quot; + (string)context.Variables[&quot;callerAppId&quot;])"
            tokens-per-minute="250000"
            token-quota="25000000"
            token-quota-period="Daily"
            estimate-prompt-tokens="true" />

        <!-- 5. Token Telemetry to Application Insights (<= 5 dimensions per Azure Monitor cap) -->
        <llm-emit-token-metric namespace="AcceleratorLLM">
            <dimension name="API ID" />
            <dimension name="Backend ID" />
            <dimension name="AcceleratorApp" value="@((string)context.Variables[&quot;accelApp&quot;])" />
            <dimension name="CallerAppId" value="@((string)context.Variables[&quot;callerAppId&quot;])" />
            <dimension name="ModelRole" value="@(context.Request.Headers.GetValueOrDefault(&quot;x-model-role&quot;, &quot;unspecified&quot;))" />
        </llm-emit-token-metric>

        <!-- 6. Keyless Backend Auth & Load-Balanced Pool Routing -->
        <authentication-managed-identity resource="https://ai.azure.com/" client-id="{{uami-apim-client-id}}" output-token-variable-name="foundry-msi-token" ignore-error="false" />
        <set-header name="Authorization" exists-action="override">
            <value>@(&quot;Bearer &quot; + (string)context.Variables[&quot;foundry-msi-token&quot;])</value>
        </set-header>
        <set-backend-service backend-id="foundry-inference-pool" />
    </inbound>
    <backend>
        <base />
    </backend>
    <outbound>
        <base />
        <llm-content-safety backend-id="content-safety-backend" window-size="1000" window-overlap-size="100">
            <categories output-type="EightSeverityLevels">
                <category name="Hate" threshold="4" />
                <category name="SelfHarm" threshold="4" />
                <category name="Sexual" threshold="4" />
                <category name="Violence" threshold="4" />
            </categories>
        </llm-content-safety>
        <choose>
            <when condition="@(context.Request.Headers.GetValueOrDefault(&quot;x-bypass-semantic-cache&quot;, &quot;false&quot;) != &quot;true&quot;)">
                <llm-semantic-cache-store duration="300" />
            </when>
        </choose>
    </outbound>
    <on-error>
        <base />
    </on-error>
</policies>
```

4. **MCP Streamable HTTP Policy (`/mcp/yahoo/*`):** Applies the same `<validate-azure-ad-token>` + inbound/outbound `<llm-content-safety backend-id="content-safety-backend" shield-prompt="true">` (`L3-W18` confirms GA support on MCP APIs in APIM) + `<rate-limit-by-key>` + `<authentication-managed-identity resource="api://{{mcp-yahoo-app-id}}" />` before forwarding JSON-RPC 2.0 Streamable HTTP calls to `ca-finagent-mcp-yahoo` (`POST/GET/DELETE /mcp`). Semantic caching is **omitted** on `/mcp/*` so live financial market quotes and stateful MCP tool calls are never stale.

### 3.5 APIM & Semantic Cache SKU / Tier Requirements (`EC-28`)

| Environment | APIM Tier | Azure Managed Redis Tier | Rationale & Hard Constraints |
|---|---|---|---|
| **Production (FinServ / ALZ Private)** | **`Premium v2`** (1+ units, Zone-Redundant) *(Alternative if inbound public + Private Link outbound is acceptable: **`Standard v2`**)* | **`Balanced_B1`** (or `MemoryOptimized_M10`, HA enabled, **RediSearch** module enabled at creation) | `Consumption` tier is **disqualified** (`llm-token-limit` and `llm-content-safety` unsupported; no VNet). `Premium v2` provides full VNet injection (private inbound gateway in `snet-apim`), Availability Zones, and multi-region gateway support. `Standard v2` supports VNet outbound integration to Private Endpoints at lower fixed cost when private inbound gateway is fronted by Front Door/App Gateway or not required. **Important:** Azure Managed Redis `RediSearch` module **must** be enabled at cache creation time (`L3-W17`); it cannot be added post-creation. |
| **Dev / Non-Prod** | **`Developer`** (or `Basic v2` + `Standard v2` if testing VNet outbound) | **`Balanced_B0`** / **`Balanced_B1`** (RediSearch enabled, non-HA) | `Developer` supports all 4 `llm-*` policies and VNet without SLA for low-cost policy/smoke testing. |

---

## 4. Identity, RBAC & Data-Boundary Matrix

### 4.1 Zero-Secret Mandate & Principal Architecture (`EC-35`, `OQ1`)

All static credentials currently in the repo (`AZURE_OPENAI_API_KEY`, `AzureKeyCredential`, `ClientSecretCredential` / `ENTRA_AGENT_CLIENT_SECRET`, `Ocp-Apim-Subscription-Key`, `SPEECH_KEY`, `MCP_API_KEY`, Web PubSub connection strings) are **prohibited** in target infrastructure.

* **Resolution of `EC-35` RBAC Auto-Assignment Conflict:** Microsoft Learn `deploy-hosted-agent` states Foundry assigns RBAC roles for models and tools automatically, whereas `agents/concepts/agent-identity` states *"Foundry doesn't automatically assign RBAC roles or other downstream permissions"* (`L3-W48`). **Architectural Rule:** IaC **must never rely on platform auto-assignment**. `Squad IaC Author` must expose a `hostedAgentPrincipalIds: string[]` parameter and explicitly deploy `avm/ptn/authorization/resource-role-assignment:0.1.2` grants on every downstream resource (Foundry Project, APIM, Cosmos DB, Foundry IQ Search, Blob Storage).
* **Disposition of `OQ1` Self-Hosted Agent Identity Gap & Squad Cast Gap:** Foundry Hosted Agents receive a dedicated **Entra Agent ID** (agent blueprint + service principal + federated credential exposed via `IDENTITY_ENDPOINT` `api-version=2019-08-01` inside the VM sandbox, `L3-W47`). Self-hosted MAF Python agents inside Azure Container Apps (`ca-finagent-app`, `ca-deepresearch-app`, `ca-advisor-app`) **do not** receive `IDENTITY_ENDPOINT`, the Python/Graph surface for self-hosted Entra Agent ID (Entra Auth SDK sidecar) is unverified (`EC-35`), and `identity` has no selectable Squad owner (`foundry-blueprint.md`). Therefore:
  1. Self-hosted Container Apps use dedicated per-workload **User-Assigned Managed Identities (`uami-*`)** for all service-to-service Azure data-plane RBAC.
  2. Human accountability for FinServ plan/recommendation approvals is cryptographically bound at the application layer in `CosmosApprovalAuditStore` (`AuditApprovalRecord`: EasyAuth `approver_oid`, `approver_upn`, `agent_session_id`, `checkpoint_id`, `payload_sha256`).
  3. Hosted Agents (`FEATURE_HOSTED_AGENTS=true`) use their dedicated **Entra Agent ID** principals for independent per-agent audit trails and Conditional Access (preview).

### 4.2 Least-Privilege RBAC Role Matrix (IaC Specification)

| Principal / Identity | Target Scope | Built-In Role / Data-Plane Permission | Purpose & Critical Constraints |
|---|---|---|---|
| **Deploying CI/CD Identity** (OIDC Federated SP) | Foundry Storage Account & Cosmos DB Account | `Storage Blob Data Contributor` + `Cosmos DB Operator` + Subnet `Microsoft.Network/virtualNetworks/subnets/join/action` | **Mandatory at ARM/Bicep deployment time** for `capabilityHosts` (`2025-12-01` / `2026-07-15-preview`) and agent subnet delegation (`virtual-networks` doc). Separate from runtime roles! |
| **Foundry Project MI** (`SystemAssigned` + `uami-foundry-proj`) | Cosmos DB Account & `enterprise_memory` DB | `Cosmos DB Operator` (account) + `Cosmos DB Built-in Data Contributor` (`00000000-0000-0000-0000-000000000002` on `enterprise_memory` DB) | Required for New Foundry Standard Agent Setup (`agent-definitions-v1`, `run-state-v1`, `<workspaceId>-state-storage-v1`) (`standard-agent-setup`). |
| **Foundry Project MI** (`SystemAssigned` + `uami-foundry-proj`) | Storage Account & Agent Containers | `Storage Account Contributor` (account) + `Storage Blob Data Contributor` (`<workspaceId>-azureml-blobstore`) + `Storage Blob Data Owner` (`<workspaceId>-azureml-agent`) | Required for BYO agent file & chunk storage (`standard-agent-setup`). |
| **Foundry Project MI** (`SystemAssigned` + `uami-foundry-proj`) | Foundry IQ (`Microsoft.Search/searchServices`) & Foundry Project | `Search Index Data Contributor` + `Search Service Contributor` (Search) + `Foundry User` (Project) | `Foundry User` on project is **mandatory** for continuous/scheduled cloud evaluation rules (`EC-25`, `L3-W67`). |
| **Foundry Project MI** & **Container Apps Environment MI** | Azure Container Registry (`acr*`) | `AcrPull` | Pulls app images into ACA and private Hosted Agent images into Foundry (supported on projects created after `2026-06-25`, `L3-W49`). |
| **Foundry IQ Search MI** (`SystemAssigned`) | **Parent Foundry `AIServices` Account** (NOT Project!) + Storage Corpus Container | `Cognitive Services OpenAI User` (on Foundry Account) + `Storage Blob Data Reader` (on corpus container) | **Critical:** Learn `agentic-retrieval-how-to-create-knowledge-base` mandates assigning `Cognitive Services OpenAI User` on the **parent Foundry account** matching `resourceUri`, never on the project or deployment. |
| **APIM System-Assigned MI** | Primary Foundry `AIServices` Account + Azure Managed Redis | `Cognitive Services OpenAI User` + Redis Data Access Policy (`Data Contributor`) | `llm-semantic-cache-lookup` strictly requires `system-assigned` identity to invoke `text-embedding-3-large` (`L3-W17`). |
| **APIM User-Assigned MI** (`uami-apim-gw`) | Primary & Secondary Foundry Accounts/Projects + Content Safety + Key Vault + `ca-finagent-mcp-yahoo` | `Foundry User` + `Cognitive Services OpenAI User` (Foundry) + `Cognitive Services User` (Content Safety) + `Key Vault Secrets User` (KV) + App Role `MCP.Invoke` (`mcp-yahoo`) | Authenticates `/foundry/*` (`https://ai.azure.com/`), `llm-content-safety` (`https://cognitiveservices.azure.com`), and `/mcp/yahoo/*`. |
| **`uami-finagent-app`** | APIM Entra App, Cosmos DB (`accelerator_state`), Foundry IQ, Web PubSub, Blob Storage, Key Vault | App Role `Gateway.Invoke` + `Cosmos DB Built-in Data Contributor` + `Search Index Data Reader` + `Web PubSub Service Owner` + `Storage Blob Data Contributor` + `Key Vault Secrets User` | Keyless runtime for `finagent_dynamic_app` (replaces `ClientSecretCredential` and Web PubSub connection string). |
| **`uami-finagent-m365`** | APIM Entra App, Cosmos DB (`accelerator_state`) | App Role `Gateway.Invoke` + `Cosmos DB Built-in Data Contributor` | Persists M365 Agents SDK turn/plan state in Cosmos DB (replaces ephemeral `MemoryStorage`). |
| **`uami-deepresearch-app`** | APIM Entra App, Cosmos DB (`accelerator_state`), Foundry IQ, Blob Storage, Document Intelligence, Web IQ AppID, Key Vault | App Role `Gateway.Invoke` + `Cosmos DB Built-in Data Contributor` + `Search Index Data Reader` + `Storage Blob Data Contributor` + `Cognitive Services User` (Doc Intelligence) + Web IQ AppID binding | Keyless runtime for `deep_research_app` (replaces `AZURE_OPENAI_API_KEY` and Doc Intelligence key). |
| **`uami-advisor-app`** | APIM Entra App, Cosmos DB (`accelerator_state`), Foundry IQ, Azure Speech, Azure AI Language | App Role `Gateway.Invoke` + `Cosmos DB Built-in Data Contributor` + `Search Index Data Reader` + `Cognitive Services Speech User` + `Cognitive Services User` (Language PII) | Keyless runtime for `advisor_productivity_app` real-time Speech transcription and managed PII redaction. |
| **Hosted Agent Entra Agent IDs** (`hostedAgentPrincipalIds`) | APIM Entra App, Foundry Project, Cosmos DB (`accelerator_state`), Foundry IQ, Blob Storage | **Explicitly assigned in IaC (`EC-35`):** App Role `Gateway.Invoke` + `Foundry User` + `Cosmos DB Built-in Data Contributor` + `Search Index Data Reader` + `Storage Blob Data Reader` | Eliminates reliance on conflicting Foundry RBAC auto-assignment docs (`L3-W48`) and isolates Hosted Agents from app-shell UAMIs. |

### 4.3 IQ Connector Delegated OBO, ACL & Compliance-Boundary Matrix

| IQ Connector / Service | Auth & Token Flow | User ACL / Permission Model | Compliance & Geographic Boundary Posture | Mandatory Policy / Code Controls |
|---|---|---|---|---|
| **`FoundryIQ`** (Azure AI Search `2026-10-01` GA) | Service auth via Workload UAMI / Agent ID (`Search Index Data Reader`) **PLUS** end-user delegated token in `x-ms-query-source-authorization` header (`EC-14`). | Query-time ACL/RBAC enforcement (GA for Blob RBAC, ADLS Gen2, SharePoint indexed ACLs; Preview for Purview labels). | **Stays inside Azure Regional + VNet Private Link boundary** *unless* preview Web/WorkIQ/Fabric knowledge sources are attached (`EC-15`). | **Fail-Closed Guard (`C4` remediation):** `FoundryIQAdapter` **must reject** calls prior to network dispatch whenever `FOUNDRY_IQ_REQUIRE_USER_ACL=true` and a valid user assertion is absent, preventing unfiltered fail-open leakage. Planner LLM must be GPT-4.1/5-series (`EC-11`). |
| **`WorkIQ`** (`workiq.svc.cloud.microsoft/mcp`) | **Delegated OAuth 2.0 OBO ONLY** (`WorkIQAgent.Ask`, `WorkIQ.Read`; optional `WorkIQ.Act`) with tenant admin consent. **App-only tokens unsupported** (`EC-16`, `EC-17`). | Strictly scoped to the signed-in M365 user's Graph/Copilot permissions (`advisor_productivity_app` & `finagent/m365` interactive sessions only). | **Crosses out of Azure VNet into M365 Cloud Boundary** (`EC-16`; content at rest in M365 Geo, processing location unverified `L2-W24`). | Gated behind `FEATURE_WORK_IQ=false` (`D2`, `D3`). **Blocked in unattended/batch jobs.** Strip/block `WorkIQ.Act` write tools (`create_entity`, `update_entity`, `delete_entity`, `do_action`) unless wrapped in `@tool(approval_mode="always_require")`. |
| **`FabricIQ`** (Data Agent GA / Ontology & Foundry Tool Preview) | **Delegated Entra User OBO** (`DataAgent.Execute.All`). **Service principals are rejected** by Ontology MCP (`EC-20`). Per-user Fabric license on `F2+`/`P1+`. | Enforces OneLake / Semantic Model / Row-Level Security (RLS) of the signed-in user. | **Cross-Boundary Warning (`EC-20`):** Learn warns Fabric Data Agent responses consumed via Foundry/MCP *may leave Fabric's compliance boundary or region*. | Gated behind `FEATURE_FABRIC_IQ=false` (`D1`, `D2`, `D4`). Requires customer compliance sign-off on Fabric tenant switch before enabling in `advisor` or `finagent`. |
| **`WebIQ`** (`api.microsoft.ai/v3`) | Entra **app-only** token (`uami-deepresearch-app` / `uami-finagent-app` Client ID bound to Web IQ AppID in `webiq.microsoft.ai`) (`EC-21`). No `x-apikey` in prod. | Public web corpus scoped via Web IQ allow/block **Scopes** (domain allowlists for SEC/regulatory/financial news). | **Leaves Azure Compliance & VNet Boundary** (`EC-21`, `EC-22`); DPA does not cover external search queries. | Gated behind `FEATURE_WEB_IQ=false` (`D2`); falls back to Tavily (`FEATURE_TAVILY_FALLBACK`) or disables external web search completely in air-gapped FinServ mode. Run outbound PII redaction middleware (`accelerator_common.middleware.pii_redaction`) on search queries before dispatch, and inbound XPIA Prompt Shield on retrieved snippets. |

---

## 5. Regional & Networking Constraints (New Foundry, Hosted Agents & AI Search)

### 5.1 Critical Regional Selection Rules (`limits-quotas-regions`, `search-region-support`)

1. **Same-Region Mandate for Foundry + VNet:** The Microsoft Foundry `AIServices` account **must** be deployed in the **exact same Azure region and subscription** as its delegated agent subnet (`snet-foundry-agents`). Dependent BYO Storage, Cosmos DB, and Foundry IQ *can* be cross-region, though co-location is strongly preferred for latency and egress cost.
2. **Avoid `eastus2` for New Dedicated Foundry IQ (AI Search):** Although `eastus2` supports New Foundry Responses, Hosted Agents, Private VNet, and GPT-5.x, Microsoft Learn (`search-region-support` footnote `^1^`, verified `2026-12-16`) flags **`eastus2` as high-demand, blocking creation of new Dedicated Foundry IQ services**.
3. **Avoid `northcentralus`, `southcentralus`, and `westus` for Primary Foundry Project:** In the New Foundry tool-by-region matrix (`limits-quotas-regions`), **Function tools = `no`** in North Central US (which legacy `gateway.config.sample.json` previously used!), South Central US, and West US; Italy North and Brazil South lack File Search; Poland Central and Spain Central lack Voice Agents; UK West supports Hosted Agents (`31` regions) **without** Responses/Agents (`30` regions).
4. **Recommended Golden Region Pairs (Full Stack Parity Verified `2026-12-16`):**
   * **US FinServ Pair (Recommended):** Primary **`eastus`** (or **`westus3`** / **`centralus`**) + Secondary Failover **`westus3`** (or **`centralus`**). All three (`eastus`, `centralus`, `westus3`) support: New Foundry Responses + Agents + Voice + Private VNet (`Yes`), Hosted Agents (`Yes`), 100% of GA/Preview Foundry Tools incl. Function + MCP + Foundry IQ (`yes`), Dedicated Zone-Redundant AI Search with Agentic Retrieval + Semantic Ranker + Query Rewrite (`westus3` additionally supports preview `Microsoft Retriever 1`), Model Router (`2025-11-18` Global & Data Zone Standard), and GPT-5.x (`gpt-5.4`, `gpt-5.4-mini`, `gpt-5.6-sol`, `gpt-5.6-luna`).
   * **EU FinServ Pair:** Primary **`swedencentral`** + Secondary **`westeurope`** (or **`francecentral`** / **`germanywestcentral`**).

### 5.2 Subnet Topology & Private DNS Requirements (`vnet-ai-spoke`: `10.20.0.0/16`)

* **Forbidden CIDR Warning (`L3-W49`):** Never place Private Endpoints in **`192.168.0.0/24`** — it overlaps the internal Hosted Agent VM sandbox network and causes `EHOSTUNREACH` even when Private DNS resolves.
* **Hosted Agent VNet Immutability:** Network injection (`snet-foundry-agents`) **must** be configured when the Foundry account is initially created; retrofitting VNet injection onto an existing Foundry account is unsupported for Hosted Agents, and private ACR pull requires a Foundry project created after **`2026-06-25`** (`virtual-networks`).

| Subnet Name (<=63 bytes) | CIDR | Delegation | Purpose & Sizing Rationale |
|---|---|---|---|
| `snet-aca` | `10.20.0.0/23` (`512` IPs) | `Microsoft.App/environments` | Workload-Profiles Container Apps Environment (`cae-accel`) hosting `finagent`, `mcp-yahoo`, `m365-host`, `deepresearch`, and `advisor`. |
| `snet-apim` | `10.20.2.0/26` (`64` IPs) | `Microsoft.ApiManagement/service` (Premium v2 injection) or `Microsoft.Web/serverFarms` (Standard v2 outbound) | APIM AI Gateway VNet integration / private gateway. |
| `snet-foundry-agents` | `10.20.3.0/24` (`256` IPs) | `Microsoft.App/environments` | **Exclusive** to one Foundry account (`/27` minimum; `/24` production baseline for concurrent Hosted Agent VM sandboxes + Standard Agent compute). |
| `snet-pe` | `10.20.4.0/24` (`256` IPs) | None (`privateEndpointNetworkPolicies: 'Disabled'`) | Hosts all PaaS Private Endpoints (Foundry Pri/Sec, Content Safety, Managed Redis, Search, Cosmos DB, Blob Storage, Speech, Language, Doc Intelligence, Web PubSub, ACR, Key Vault). |
| `snet-cicd-runners` | `10.20.5.0/27` (`32` IPs) | None | Self-hosted GitHub Actions / ADO runners inside the VNet (required because `azd up` / ACR push / Foundry data-plane checks cannot run from public internet once `publicNetworkAccess: 'Disabled'`). |

**Required Private DNS Zones (`avm/ptn/network/private-link-private-dns-zones:0.7.4`):**
* Foundry (`account` subresource creates 3 zones!): `privatelink.services.ai.azure.com`, `privatelink.openai.azure.com`, `privatelink.cognitiveservices.azure.com`
* Foundry IQ (AI Search): `privatelink.search.windows.net`
* Cosmos DB (NoSQL): `privatelink.documents.azure.com`
* Azure Managed Redis: `privatelink.redisenterprise.cache.azure.net`
* Storage (Blob): `privatelink.blob.core.windows.net`
* Container Registry: `privatelink.azurecr.io`
* Container Apps Environment: `<cae-default-domain>` private zone
* Web PubSub: `privatelink.webpubsub.azure.com`
* Key Vault: `privatelink.vaultcore.azure.net`
* Azure Monitor Private Link Scope (AMPLS, optional strict mode): `privatelink.monitor.azure.com`, `privatelink.oms.opinsights.azure.com`, `privatelink.ods.opinsights.azure.com`, `privatelink.agentsvc.azure-automation.net`

---

## 6. Low-Level Design (LLD) — Bicep-Friendly Resource & AVM Module Table

All AVM module names and versions below were verified against the official Bicep Public Registry (`mcr.microsoft.com/v2/bicep/.../tags/list`) and AVM CSV indexes (`https://aka.ms/avm`) on **`2026-12-16`**. Tokens in Name Patterns: `{workload}` = `accel`, `{env}` = `dev|stg|prod`, `{reg}` = `eus` (Primary `eastus`) / `wus3` (Secondary `westus3`).

> **Note on Composite Pattern vs. Granular Resource Modules for `Squad IaC Author`:** `br/public:avm/ptn/ai-ml/ai-foundry:0.7.1` natively orchestrates `Microsoft.CognitiveServices/accounts` (`2025-06-01`), `accounts/projects` (`2025-12-01`), `accounts/capabilityHosts` (`2025-12-01`), `accounts/projects/capabilityHosts` (`2025-12-01`), `accounts/projects/connections` (`2025-12-01`), and `accounts/deployments` (`2025-06-01`). Do **not** use `avm/ptn/ai-platform/baseline` (marked `Deprecated` in AVM catalog). In the table below, both the granular resource rows and their governing AVM module/pattern pins are explicitly mapped so `Squad IaC Author` has 1:1 resource clarity.

| Resource Type | Name Pattern | SKU | Region | Dependencies | AVM Module |
|---|---|---|---|---|---|
| `Microsoft.OperationalInsights/workspaces` | `law-{workload}-{env}-{reg}` | `PerGB2018` (90–730d retention per FinServ policy; daily quota cap in `dev`) | Primary (`eastus`) | None (or Hub Mgmt Sub) | `br/public:avm/res/operational-insights/workspace:0.16.2` |
| `Microsoft.Insights/components` | `appi-{workload}-{env}-{reg}` | `web` (Workspace-based; OTLP ingestion enabled; custom metrics with dimensions enabled) | Primary (`eastus`) | `law-{workload}-{env}-{reg}` | `br/public:avm/res/insights/component:0.8.0` |
| `Microsoft.Network/networkSecurityGroups` | `nsg-{subnet}-{workload}-{env}-{reg}` (5 NSGs: `aca`, `apim`, `foundry-agents`, `pe`, `runners`) | Standard (Allow `AzureActiveDirectory` + `control-{reg}.identity.azure.net` on `foundry-agents`) | Primary (`eastus`) | `law-{workload}-{env}-{reg}` | `br/public:avm/res/network/network-security-group:0.5.4` |
| `Microsoft.Network/virtualNetworks` | `vnet-{workload}-{env}-{reg}` (`10.20.0.0/16` with 5 subnets per §5.2; peered to Hub) | Standard | Primary (`eastus`) | `nsg-*` | `br/public:avm/res/network/virtual-network:0.10.2` (Hub greenfield option: `br/public:avm/ptn/network/hub-networking:0.5.0`) |
| `Microsoft.Network/privateDnsZones` | Private Link zones per §5.2 (linked to Spoke & Hub VNets when not Hub-managed) | Standard | `global` | `vnet-{workload}-{env}-{reg}` | `br/public:avm/ptn/network/private-link-private-dns-zones:0.7.4` (single zone: `br/public:avm/res/network/private-dns-zone:0.8.1`) |
| `Microsoft.ManagedIdentity/userAssignedIdentities` | `uami-{comp}-{workload}-{env}-{reg}` (`comp` in `apim`, `foundry-proj`, `finagent`, `mcp-yahoo`, `m365`, `deepresearch`, `advisor`) | Standard (7 identities) | Primary (`eastus`) | None | `br/public:avm/res/managed-identity/user-assigned-identity:0.6.0` |
| `Microsoft.KeyVault/vaults` | `kv-{workload}-{env}-{reg}` | `premium` (HSM-backed CMK support) or `standard`; `enableRbacAuthorization: true`, `publicNetworkAccess: 'Disabled'` | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privatelink.vaultcore.azure.net`, `law-*` | `br/public:avm/res/key-vault/vault:0.15.0` |
| `Microsoft.ContainerRegistry/registries` | `acr{workload}{env}{reg}` | `Premium` (required for Private Endpoint, zone redundancy & private Hosted Agent pull) | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privatelink.azurecr.io`, `law-*` | `br/public:avm/res/container-registry/registry:0.13.3` |
| `Microsoft.Storage/storageAccounts` | `st{workload}{env}{reg}` | `Standard_ZRS` (`StorageV2`, `allowSharedKeyAccess: false`, `publicNetworkAccess: 'Disabled'`; containers: Foundry BYO + `research-uploads` + `iq-sec-corpus` + `iq-playbooks`) | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privatelink.blob.core.windows.net`, `law-*` | `br/public:avm/res/storage/storage-account:0.33.4` |
| `Microsoft.DocumentDB/databaseAccounts` | `cosmos-{workload}-{env}-{reg}` | NoSQL, Provisioned Autoscale (`>=4,000 RU/s` total: `3,000 RU/s` min for Foundry `enterprise_memory` DB + `1,000–4,000 RU/s` for `accelerator_state` DB [`sessions`, `checkpoints_maf_1_28`, `hitl_approval_audit`, `m365_state`]), Zone-Redundant, `disableKeyBasedMetadataWriteAccess: true`, `publicNetworkAccess: 'Disabled'` | Primary (`eastus`) (+ multi-region read/backup in `westus3`) | `vnet-*` (`snet-pe`), `privatelink.documents.azure.com`, `law-*` | `br/public:avm/res/document-db/database-account:0.21.2` |
| `Microsoft.Search/searchServices` | `srch-{workload}-{env}-{reg}` | `standard` (`S1`+, 2+ replicas for ZRS SLA; `Basic` min in `dev`); RBAC auth-only (`disableLocalAuth: true`), Semantic Ranker `standard`, Agentic Retrieval `knowledgeRetrieval: 'standard'` (`2026-10-01` GA), `SystemAssigned` MI enabled; **Confidential Computing OFF** (incompatible with agentic retrieval) | Primary (`eastus` or `westus3` — **do NOT use `eastus2` for new Dedicated Search**) | `vnet-*` (`snet-pe`), `privatelink.search.windows.net`, `aif-{workload}-{env}-eus` (for Search MI -> OpenAI User role) | `br/public:avm/res/search/search-service:0.13.1` |
| `Microsoft.CognitiveServices/accounts` *(Foundry Primary)* | `aif-{workload}-{env}-eus` | `S0` (`kind: 'AIServices'`, `allowProjectManagement: true`, `customSubDomainName` set, `publicNetworkAccess: 'Disabled'`, `networkInjections` -> `snet-foundry-agents` at creation time; deployments: `gpt-5.6-sol`, `gpt-5.4`, `gpt-5.4-mini`/`gpt-5.6-luna`, `text-embedding-3-large`, optional `model-router` `2025-11-18`) | Primary (`eastus`) — **must match `vnet-*` region** | `vnet-*` (`snet-foundry-agents` & `snet-pe`), 3 Foundry Private DNS zones, `cosmos-*`, `st*`, `srch-*`, `kv-*`, `appi-*` | `br/public:avm/ptn/ai-ml/ai-foundry:0.7.1` (account-only module: `br/public:avm/res/cognitive-services/account:0.19.3`) |
| `Microsoft.CognitiveServices/accounts/projects` & `.../capabilityHosts` | `proj-{workload}-{env}-eus` & `caphost-standard` | Foundry Project v2 (`2025-12-01`) + Standard Agent Capability Host (`threadStorageConnections` -> `cosmos-*`, `storageConnections` -> `st*`, `vectorStoreConnections` -> `srch-*`, App Insights + private ACR connections) | Primary (`eastus`) | `aif-{workload}-{env}-eus`, `uami-foundry-proj-*`, caller RBAC pre-grants (§4.2) | `br/public:avm/ptn/ai-ml/ai-foundry:0.7.1` |
| `Microsoft.CognitiveServices/accounts` *(Foundry Secondary Failover)* | `aif-{workload}-{env}-wus3` | `S0` (`kind: 'AIServices'`, `publicNetworkAccess: 'Disabled'`; matching model deployments `gpt-5.6-sol`, `gpt-5.4`, `gpt-5.4-mini`, `model-router` for APIM Priority-2 failover) | Secondary (`westus3`) | `vnet-*` (`snet-pe` cross-region PE), 3 Foundry Private DNS zones | `br/public:avm/res/cognitive-services/account:0.19.3` |
| `Microsoft.CognitiveServices/accounts` *(Content Safety)* | `aacs-{workload}-{env}-{reg}` | `S0` (`kind: 'ContentSafety'`, `disableLocalAuth: true`, `publicNetworkAccess: 'Disabled'`) | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privatelink.cognitiveservices.azure.com` | `br/public:avm/res/cognitive-services/account:0.19.3` |
| `Microsoft.CognitiveServices/accounts` *(Speech — Advisor)* | `spch-{workload}-{env}-{reg}` | `S0` (`kind: 'SpeechServices'`, `disableLocalAuth: true`, `publicNetworkAccess: 'Disabled'`) | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privatelink.cognitiveservices.azure.com` | `br/public:avm/res/cognitive-services/account:0.19.3` |
| `Microsoft.CognitiveServices/accounts` *(AI Language PII — Advisor)* | `lang-{workload}-{env}-{reg}` | `S` (`kind: 'TextAnalytics'`, `disableLocalAuth: true`, `publicNetworkAccess: 'Disabled'`) | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privatelink.cognitiveservices.azure.com` | `br/public:avm/res/cognitive-services/account:0.19.3` |
| `Microsoft.CognitiveServices/accounts` *(Document Intelligence — Research)* | `di-{workload}-{env}-{reg}` | `S0` (`kind: 'FormRecognizer'`, `disableLocalAuth: true`, `publicNetworkAccess: 'Disabled'`) | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privatelink.cognitiveservices.azure.com` | `br/public:avm/res/cognitive-services/account:0.19.3` |
| `Microsoft.Cache/redisEnterprise` | `redis-{workload}-{env}-{reg}` | `Balanced_B1` (`prod` HA + Zone-Redundant; `Balanced_B0` `dev`), **RediSearch module enabled at creation**, Microsoft Entra auth enabled, `publicNetworkAccess: 'Disabled'` | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privatelink.redisenterprise.cache.azure.net` | `br/public:avm/res/cache/redis-enterprise:0.6.0` |
| `Microsoft.ApiManagement/service` (+ child `api`, `backend`, `policy`, `product`, `logger`, `cache`, `named-value`) | `apim-{workload}-{env}-{reg}` | `Premium v2` (`prod` Zone-Redundant + VNet injection) or `Standard v2` (VNet outbound + PE); `Developer` in `dev`. Identity: **`SystemAssigned, UserAssigned`** (`uami-apim-*`) | Primary (`eastus`) | `vnet-*` (`snet-apim` & `snet-pe`), `uami-apim-*`, `aif-*`, `aacs-*`, `redis-*`, `appi-*` | `br/public:avm/res/api-management/service:0.16.0` + children `api:0.2.2`, `backend:0.2.2`, `policy:0.1.2`, `product:0.2.3`, `logger:0.2.2`, `cache:0.1.3`, `named-value:0.1.3` |
| `Microsoft.SignalRService/webPubSub` | `wps-finagent-{env}-{reg}` | `Standard_S1` (`disableLocalAuth: true`, `publicNetworkAccess: 'Disabled'` or Private Endpoint + client token access for browser WS) | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privatelink.webpubsub.azure.com`, `law-*` | `br/public:avm/res/signal-r-service/web-pub-sub:0.7.2` |
| `Microsoft.App/managedEnvironments` | `cae-{workload}-{env}-{reg}` | Workload Profiles (`Consumption` + `D4` dedicated profile), Zone-Redundant (`prod`), internal VNet `snet-aca` | Primary (`eastus`) | `vnet-*` (`snet-aca`), `law-*`, `appi-*` | `br/public:avm/res/app/managed-environment:0.17.1` (LZA composite option: `br/public:avm/ptn/aca-lza/hosting-environment:0.7.0`) |
| `Microsoft.App/containerApps` *(FinAgent App Shell)* | `ca-finagent-app-{env}-{reg}` | Consumption / D4 (`1.0 vCPU, 2 GiB`, min 1–max 5 replicas; EasyAuth enabled; `uami-finagent-*`) | Primary (`eastus`) | `cae-*`, `acr*`, `apim-*`, `cosmos-*`, `wps-*`, `srch-*` | `br/public:avm/res/app/container-app:0.23.1` |
| `Microsoft.App/containerApps` *(Yahoo Finance MCP 2.x)* | `ca-finagent-mcp-yahoo-{env}-{reg}` | Consumption (`0.5 vCPU, 1 GiB`, **internal-only ingress** `:8000/mcp` Streamable HTTP; `uami-mcp-yahoo-*`) | Primary (`eastus`) | `cae-*`, `acr*`, `apim-*` | `br/public:avm/res/app/container-app:0.23.1` |
| `Microsoft.App/containerApps` *(FinAgent M365 Host)* | `ca-finagent-m365-{env}-{reg}` | Consumption (`0.5 vCPU, 1 GiB`, Bot Service HTTPS ingress, `uami-m365-*`, Cosmos state) | Primary (`eastus`) | `cae-*`, `acr*`, `apim-*`, `cosmos-*` | `br/public:avm/res/app/container-app:0.23.1` |
| `Microsoft.App/containerApps` *(Deep Research App Shell)* | `ca-deepresearch-app-{env}-{reg}` | D4 Profile (`2.0 vCPU, 4 GiB`, extended request/WS timeout for 60-min runs; EasyAuth; `uami-deepresearch-*`) | Primary (`eastus`) | `cae-*`, `acr*`, `apim-*`, `cosmos-*`, `st*`, `di-*`, `srch-*` | `br/public:avm/res/app/container-app:0.23.1` |
| `Microsoft.App/containerApps` *(Advisor Productivity App Shell)* | `ca-advisor-app-{env}-{reg}` | D4 Profile (`1.0 vCPU, 2 GiB`, session affinity / WS audio enabled; EasyAuth; `uami-advisor-*`) | Primary (`eastus`) | `cae-*`, `acr*`, `apim-*`, `cosmos-*`, `spch-*`, `lang-*`, `srch-*` | `br/public:avm/res/app/container-app:0.23.1` |
| `Microsoft.Network/privateEndpoints` | `pe-{target}-{workload}-{env}-{reg}` | Standard (deployed in `snet-pe` `10.20.4.0/24` when not emitted inline via AVM `privateEndpoints` child array) | Primary (`eastus`) | `vnet-*` (`snet-pe`), `privateDnsZones` | `br/public:avm/res/network/private-endpoint:0.12.2` |
| `Microsoft.Authorization/roleAssignments` | Deterministic `guid(scope, principalId, roleDefinitionId)` | All RBAC grants in §4.2, **including explicit `hostedAgentPrincipalIds` grants (`EC-35`)** | `global` (scoped) | Target resources + `uami-*` + `hostedAgentPrincipalIds` | `br/public:avm/ptn/authorization/resource-role-assignment:0.1.2` & `br/public:avm/ptn/authorization/role-assignment:0.2.4` |
| `Microsoft.WebIQ/accounts` *(Opt-In Flagged `FEATURE_WEB_IQ`)* | `webiq-{workload}-{env}` | `G3` (`kind: 'WebIQ.Grounding'`, `api-version: 2026-06-01-preview`, paid subscription required; control-plane billing resource only — traffic goes to `api.microsoft.ai`) | `global` | Subscription `Microsoft.WebIQ` provider registration + Web IQ Portal AppID binding | **`AVM Portfolio Gap`** (no published AVM module in `BicepResourceModules.csv` as of `2026-12-16`; author conditional native resource behind `enableWebIq` bool) |

### 6.1 Documented Non-ARM / AVM Portfolio Gaps (Charter Step 2.5)

1. **`Microsoft.WebIQ/accounts` (`2026-06-01-preview`):** No AVM module exists. Requires paid Azure subscription allow-listing, interactive Terms of Use acceptance, and post-provisioning AppID + Entra Client ID binding in `https://webiq.microsoft.ai`.
2. **Foundry Hosted Agent Versions (`ResponsesHostServer` on port `8088`):** Provisioned via Foundry data-plane SDK (`azure-ai-projects>=2.12.0` `agents.create_version` with `kind: "hosted"`, `cpu: "1"`, `memory: "2Gi"`, `protocol_versions: [{protocol: "responses", version: "2.0.0"}]`) or `azd` (`microsoft.foundry` extension) by `Squad Deployer` from VNet-connected runners, not ARM Bicep.
3. **Foundry IQ Knowledge Bases & Knowledge Sources (`2026-10-01` GA):** Search data-plane entities (`knowledgebases` / `knowledgesources`) created via `azure-search-documents` / Search REST API after Bicep provisions `Microsoft.Search/searchServices` and RBAC.
4. **Work IQ & Fabric IQ Connections:** SaaS / Fabric tenant resources consumed via OBO MCP/Foundry Tool endpoints; no Azure ARM resource is provisioned in the AI Application Spoke (only Foundry Project connections if using Foundry-managed tools).

---

## 7. Scoped Foundry Blueprint Blocks & Evidence Contract

Per `foundry-blueprint.md`, this charter records the platform architecture decisions for **`Tools and Actions`**, **`Models`**, and **`Operations`**, plus the **Evidence and Compatibility Contract** for claims introduced or interpreted by this HLD/LLD.

### 7.1 Scoped Foundry Blueprint Blocks

| Block | Decision Inputs & Questions | Recommendation & Rationale | Applicable Constraints | Expected Artifact & Receiving Owner | Handoff Prerequisites & Source Claims |
|---|---|---|---|---|---|
| **Tools and Actions** | Yahoo MCP uses legacy SSE + static key; `APIMHeaderInjector` bypasses gateway; WorkIQ/FabricIQ require user OBO; Foundry IQ has fail-open ACL doc conflict (`EC-14`). | Standardize internal MCP servers on **MCP 2.x Streamable HTTP (`/mcp`)** behind APIM (`validate-azure-ad-token` + `llm-content-safety`). Enforce `@tool(approval_mode="always_require")` + `AgentSession`-bound `ctx.request_info` HITL on plan/recommendation/external actions. Enforce app-layer fail-closed `x-ms-query-source-authorization` guard in `FoundryIQAdapter`. | WorkIQ (`EC-16`) & Ontology MCP (`EC-20`) reject app-only tokens. Function tools unsupported in `northcentralus`/`southcentralus`/`westus`. | APIM `/mcp/*` policy & RBAC spec (this doc §3–§4) -> `Squad IaC Author`, `Squad Implementor`, `Security Planner` (`.agt/policy.json`). | Entra App IDs, scopes, and fail-closed ACL unit/lab test before enabling external/write tools (`EC-05`, `EC-06`, `EC-14`, `EC-16`, `EC-20`, `EC-28`, `EC-35`). |
| **Models** | `o1` retired `2026-11-19`; `gpt-4o (2024-05-13)` retires `2027-01-14` (PTU not auto-upgraded); remaining `4o`/`4.1-mini` retire `2027-04-14` (`EC-30`). Foundry IQ planner requires GPT-4.1/5-series (`EC-11`). | Deploy `gpt-5.6-sol` (`MODEL_PLANNER` / `MODEL_SYNTHESIZER`), `gpt-5.4` (`MODEL_SPECIALIST`), `gpt-5.4-mini` or `gpt-5.6-luna` (`MODEL_FAST` + composite eval judge `L3-W30`), `text-embedding-3-large` (APIM semantic cache + Search vectorization), and optional customer-deployed `model-router` (`2025-11-18`) across Primary (`eastus`) and Secondary (`westus3`) Foundry accounts behind `foundry-inference-pool`. Keep `model: auto` behind `FEATURE_AUTO_MODEL_ROUTER=false`. | GPT-5.6+ 12h prompt-cache writes incur charges (`L3-W31`). Reasoning models omit `temperature`. | Foundry account deployments in LLD (§6) + `ModelAliasResolver` -> `Squad IaC Author`, `Squad Cost Manager`, `Squad Implementor`. | Regional TPM/PTU quota check (`D5`) and baseline offline eval pass before retiring legacy deployments (`EC-11`, `EC-23`, `EC-30`). |
| **Operations** | `otel-collector-config.yaml` only exports to console `debug`; Collector->Azure Monitor uses community contrib components (`EC-27`); Hosted Agents delete inactive sessions after 30d and cap agent versions at 1,000 (`L3-W35`, `limits-quotas-regions`). | Wire MAF `configure_otel_providers()` + `azure-monitor-opentelemetry>=1.8.13,<2` directly to **Application Insights native OTLP ingestion** (`ENABLE_SENSITIVE_DATA=false`), link App Insights to Foundry Project v2 for server-side traces & continuous evaluation, emit APIM `llm-emit-token-metric` (`<=5` dimensions), and prevent agent version cap exhaustion (`1,000` limit) via SHA-256 digest idempotency in `FoundryRuntimeFactory`. | Avoid `tool_call_accuracy` / `groundedness` evaluators on Foundry IQ / Web Search / Fabric tool turns (`EC-24`/`W65`). Hosted `Invocations` guardrails pass unscreened unless moderation settings are explicitly set (`EC-34`). | Observability & APIM telemetry topology (§2, §3.4, §6) -> `Squad Observability Planner`, `Squad Prompt Engineer`, `Squad Deployer`. | App Insights custom-dimension metrics enabled; `Foundry User` assigned to Project MI for scheduled evals (`EC-08`, `EC-24`–`EC-28`, `EC-32`, `EC-34`). |

### 7.2 Evidence and Compatibility Contract (Architecture Addendum)

All SDK/platform claims `EC-01`–`EC-37` in `.copilot-tracking/research/2026-12-16/2026-12-16-accelerator-maf-iq-foundry-upgrade-research.md` remain incorporated by reference. The rows below record the Azure infrastructure, AVM, regional, and gateway claims verified on **`2026-12-16`** specifically for this HLD/LLD.

| Claim ID & Block | Claim & Applicability | Official Source | Verified On | Service Status | Feature Status | Regional Availability | SDK / API / Module Baseline | Compatibility Evidence | Verification Outcome | Customer Decision |
|---|---|---|---|---|---|---|---|---|---|---|
| **ARCH-01** (`Operations` / IaC) | AVM `avm/ptn/ai-ml/ai-foundry:0.7.1` deploys Foundry Account + Project v2 + `capabilityHosts` (`2025-12-01`); `avm/ptn/ai-platform/baseline` is Deprecated; all 24 `avm/res/*` & `avm/ptn/*` versions in §6 exist in MCR. | https://raw.githubusercontent.com/Azure/Azure-Verified-Modules/main/docs/static/module-indexes/BicepPatternModules.csv ; https://raw.githubusercontent.com/Azure/bicep-registry-modules/main/avm/ptn/ai-ml/ai-foundry/README.md ; `https://mcr.microsoft.com/v2/bicep/.../tags/list` | `2026-12-16` | GA | GA (`0.x` AVM semver) | Per underlying Azure RP | Bicep AVM pins in §6 (`ai-foundry:0.7.1`, `api-management/service:0.16.0`, `search-service:0.13.1`, etc.) | `documentation-supported` | `verified` (next action: `bicep build` + `what-if` in `Squad IaC Author` / `Squad Deployer`) | `ga_core_plus_flagged_preview` |
| **ARCH-02** (`Models` / `Tools`) | New Foundry Responses/Agents/Private VNet supported in 30 regions; `northcentralus`/`southcentralus`/`westus` lack Function tool support; agent version cap is 1,000 (HTTP 400 terminal). | https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/limits-quotas-regions | `2026-12-16` | GA | GA (Copilot harness Preview) | Supported in `eastus`, `westus3`, `centralus`, `swedencentral`, `westeurope`; unsupported Function tool in `northcentralus` | Foundry Agent Service v2 (`azure-ai-projects>=2.12.0`, Responses `/openai/v1/responses`) | `documentation-supported` | `verified` (next action: confirm tenant GPT-5.x quota in `eastus`/`westus3` `D5`) | `ga_core_plus_flagged_preview` |
| **ARCH-03** (`Operations` / Network) | Foundry Standard Agent VNet setup requires `/27+` (`/24` prod) subnet delegated to `Microsoft.App/environments` in same region/sub as Foundry; `192.168.0.0/24` collides with Hosted Agent sandbox; Hosted Agent VNet must be set at account creation; private ACR supported on projects created after `2026-06-25`; Cosmos DB needs `>=3,000 RU/s` (`agent-definitions-v1`, `run-state-v1`, `<workspaceId>-state-storage-v1`). | https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/virtual-networks ; https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/standard-agent-setup | `2026-12-16` | GA | GA | Supported in 30 Private VNet regions (`eastus`, `westus3`, etc.) | `Microsoft.CognitiveServices/accounts/projects/capabilityHosts@2025-12-01` | `documentation-supported` | `verified` (next action: verify caller holds `Storage Blob Data Contributor` + `Cosmos DB Operator` before `azd`/`bicep` deploy) | `hybrid_app_plus_hosted_agents` |
| **ARCH-04** (`Grounding` / Regional) | Foundry IQ (`2026-10-01` GA) requires Basic+ tier for MI model access & Standard billing plan; Search MI needs `Cognitive Services OpenAI User` on parent Foundry Account (not project); **`eastus2` blocks new Dedicated Search creation** due to high demand; Confidential Computing breaks agentic retrieval. | https://learn.microsoft.com/en-us/azure/search/search-region-support ; https://learn.microsoft.com/en-us/azure/search/agentic-retrieval-how-to-create-knowledge-base ; https://learn.microsoft.com/en-us/azure/search/agentic-retrieval-how-to-enable-disable | `2026-12-16` | GA | GA (`2026-10-01`); Retriever 1 Preview (`2026-11-01-preview`) | Supported in `eastus`, `centralus`, `westus3` (incl. Retriever 1), `swedencentral`; Dedicated blocked in `eastus2` & `uaenorth` | `azure-search-documents==12.1.0` (`api-version=2026-10-01`) | `documentation-supported` | `verified` (ACL fail-open conflict `EC-14` remains `conflicting` -> fail-closed guard required) | `flagged_with_fallbacks` |
| **ARCH-05** (`Tools` / Gateway) | APIM `llm-semantic-cache-lookup` requires Azure Managed Redis with **RediSearch** enabled at creation and `embeddings-backend-auth="system-assigned"`; `llm-emit-token-metric` caps custom dimensions at 5 (`1,000` active series/namespace); `llm-content-safety` & `llm-token-limit` exclude Consumption tier and `llm-content-safety` supports MCP APIs. | https://learn.microsoft.com/en-us/azure/api-management/llm-semantic-cache-lookup-policy ; .../azure-openai-enable-semantic-caching ; .../llm-emit-token-metric-policy ; .../llm-content-safety-policy | `2026-12-16` | GA | GA (token categories Preview) | All APIM v2 / Premium regions (`eastus`, `westus3`) | APIM `Standard v2` / `Premium v2` + `Microsoft.Cache/redisEnterprise` (`Balanced_B1`) | `documentation-supported` | `verified` | `ga_core_plus_flagged_preview` |
| **ARCH-06** (`Tools` / Web IQ) | Web IQ deploys as `Microsoft.WebIQ/accounts@2026-06-01-preview` (`location: 'global'`, `kind: 'WebIQ.Grounding'`, `sku: 'G3'`), requires paid subscription + `webiq.microsoft.ai` AppID binding, is not in VNet data path (`api.microsoft.ai`), and has no AVM module. | https://learn.microsoft.com/en-us/web-iq/overview ; https://learn.microsoft.com/en-us/web-iq/get-started/deploy-azure-cli | `2026-12-16` | GA | Preview ARM API (`2026-06-01-preview`) | `global` control plane; `api.microsoft.ai` global endpoint | REST / MCP (`api.microsoft.ai/v3`); no AVM module | `documentation-supported` | `verified` (processing residency & ToU retention unverified `G1`/`G2`) | `flagged_with_fallbacks` (pending `D2`) |

---

## 8. Architecturally Significant Requirements (ASR Triggers) & Handoff Candidates

### 8.1 ASR Triggers (ADR Seeds for `ADR Creator`)

| ASR ID | Decision Title | Architectural Significance (Why an ADR is Warranted) | Chosen Direction |
|---|---|---|---|
| **ASR-01** | Hybrid Container Apps Shells + Opt-In Foundry Hosted Agents (`ResponsesHostServer`) | Splits interactive UI/WebSocket/real-time Speech ingress from VM-isolated sandboxed agent compute (`:8088`), introducing immutable VNet injection at Foundry creation and RC Python hosting packages (`1.0.0rc1`). | Keep FastAPI+React+Speech/WebPubSub on ACA (`snet-aca`); deploy Hosted Agents into `snet-foundry-agents` behind `FEATURE_HOSTED_AGENTS=false` pilot flag. |
| **ASR-02** | Unified APIM AI Gateway Fronting Both OpenAI v1/Foundry v2 and MCP 2.x Streamable HTTP | Eliminates `APIMHeaderInjector` client monkey-patch, centralizes TPM quotas, `llm-content-safety` Prompt Shield across LLM + `/mcp` traffic, Managed Redis semantic caching, and multi-region circuit breaking. | Route 100% of `/foundry/openai/v1/*`, `/foundry/api/projects/*`, and `/mcp/*` through APIM (`Premium v2`/`Standard v2`) with Entra JWT inbound and Managed Identity (`https://ai.azure.com/`) outbound. |
| **ASR-03** | Explicit IaC RBAC for Entra Agent IDs (`EC-35`) & Per-App UAMI + Cosmos Audit Binding (`OQ1`) | Resolves conflicting Microsoft Learn guidance on Hosted Agent RBAC auto-assignment and bridges the self-hosted Python Entra Agent ID SDK gap for regulated FinServ non-repudiation. | Assign all downstream RBAC explicitly in Bicep for both `uami-*` and `hostedAgentPrincipalIds`; bind human approvals to EasyAuth `approver_oid` + `AgentSession` in `CosmosApprovalAuditStore`. |
| **ASR-04** | Pluggable IQ Data-Boundary & Fail-Closed Query ACL Enforcement (`FoundryIQ`, `WorkIQ`, `FabricIQ`, `WebIQ`) | Prevents silent fail-open document leakage on `FoundryIQ` (`EC-14`) and governs cross-boundary data transit into M365 (`WorkIQ`), Fabric (`FabricIQ`), and public search (`WebIQ`). | Enforce app-layer fail-closed `x-ms-query-source-authorization` guard on `FoundryIQ`; gate `WorkIQ`/`FabricIQ` (OBO-only) and `WebIQ` (PII-scrubbed outbound) behind `FEATURE_*` flags with local/Tavily fallbacks. |
| **ASR-05** | Primary/Secondary Region Pairing (`eastus` + `westus3`) Avoiding `eastus2` Dedicated Search & `northcentralus` Tool Gaps | Avoids deployment-blocking `eastus2` Dedicated AI Search capacity restrictions and `northcentralus` Function-tool unavailability while preserving full New Foundry, Hosted Agent, and GPT-5.x parity. | Standardize default region parameters on `eastus` (Primary) + `westus3` (Secondary model failover), with `swedencentral` + `westeurope` as the EU alternative. |

### 8.2 Advisory Handoff Candidates (For Squad Coordinator Dispatch)

1. **`Squad IaC Author` (`hve-squad:squad-iac-author`):** Convert §3.4 (APIM policies/backends), §4.2 (RBAC matrix including `hostedAgentPrincipalIds` and deploying-caller pre-checks), §5.2 (VNet/subnets/Private DNS avoiding `192.168.0.0/24`), and §6 (LLD resource table & pinned AVM modules) into modular Bicep under `infra/` following `.github/instructions/coding-standards/bicep/bicep.instructions.md`.
2. **`ADR Creator` (`hve-squad:adr-creation`):** Author MADR / Y-Statement ADRs from `ASR-01` through `ASR-05` under `docs/adr/`.
3. **`System Architecture Reviewer` (`hve-squad:system-architecture-reviewer`):** Independently review architectural trade-offs (APIM `Premium v2` vs. `Standard v2` inbound posture, single vs. split Cosmos DB account for `enterprise_memory` and `accelerator_state`, and ACA vs. Hosted Agent runtime split).
4. **`Security Planner` (`hve-squad:security-planner`):** Author `.agt/policy.json` (`strict` baseline via `agt-policy-authoring` if approved or native security model), validate APIM `llm-content-safety` thresholds, Foundry IQ fail-closed ACL lab test plan (`EC-14`), and `D2` external compliance-boundary controls.
5. **`Squad Cost Manager` (`hve-squad:squad-cost-manager`):** Produce FinOps cost estimate across APIM `Premium v2` vs `Standard v2`, Azure Managed Redis `Balanced_B1`, Cosmos DB `>=4,000 RU/s` baseline, Foundry IQ `S1` + agentic retrieval tokens, GPT-5.x / `model-router` + 12h prompt-cache writes, Web IQ `G3` per-1K queries, and Hosted Agent vCPU/GiB session concurrency.
6. **`Squad Observability Planner` (`hve-squad:squad-observability-planner`):** Define OTel GenAI span schema (`invoke_agent`, `invoke_workflow`, `execute_tool`), App Insights OTLP ingestion alerts, and APIM `AcceleratorLLM` token budget dashboards with `ENABLE_SENSITIVE_DATA=false`.

---

## 9. Unresolved Input Gaps & Risks (`clarifying_questions`)

Per Charter Step 1.3, this architecture **does not guess** tenant-specific entitlements, compliance regimes, or production SLAs. The following items remain open for customer confirmation before production `Squad Deployer` execution (none block `Squad IaC Author` parameterizing the Bicep templates):

1. **Target Compliance Regime & Encryption Boundary (`Q-ARCH-1`):** Must production storage, Cosmos DB, Foundry, and Search enforce Customer-Managed Keys (`CMK` in `kv-{workload}-prod-{reg}` — supported by `avm/ptn/ai-ml/ai-foundry:0.7.1`) for SEC Rule 17a-4 / FINRA 4511 books-and-records immutability (including WORM immutable Blob policies on audit exports), or are Microsoft-Managed Keys (`MMK`) sufficient?
2. **RPO / RTO, Availability Target & APIM Tier Selection (`Q-ARCH-2`):** What is the target availability SLA (e.g., `99.9%` single-region ZRS vs. `99.99%` active-active multi-region) and RPO/RTO budget, and does the customer approve **`Premium v2`** APIM (full private VNet inbound + AZs) vs. **`Standard v2`** APIM (outbound VNet + Private Link)?
3. **Target Region & GPT-5.x / PTU Quota Confirmation (`D5` / `Q-ARCH-3`):** Confirm whether `eastus` + `westus3` meets customer data-residency policies and has sufficient Standard/DataZone TPM (or non-auto-upgraded PTU migration quota) ahead of the **`2027-01-14`** `gpt-4o (2024-05-13)` retirement.
4. **External Compliance Boundary & Preview Sign-Off (`D1`–`D4` / `Q-ARCH-4`):** Confirm security/compliance sign-off before flipping `FEATURE_WEB_IQ`, `FEATURE_WORK_IQ` (plus per-user M365 Copilot vs. Copilot Credits licensing `D3`), `FEATURE_FABRIC_IQ` (plus OneLake/Fabric `F2+` existence `D4`), or `FEATURE_HOSTED_AGENTS` (`1.0.0rc1` RC SDKs `D1`) to `true`.
5. **Identity Verification (`OQ1` / `Q-ARCH-5`):** Confirm in a sandbox tenant: (a) Hosted Agent Entra Agent ID principal lookup flow for passing `hostedAgentPrincipalIds` into IaC role assignments (`EC-35`), and (b) whether self-hosted Container Apps require the Entra Auth SDK sidecar or remain on UAMI + EasyAuth `approver_oid` audit binding.
