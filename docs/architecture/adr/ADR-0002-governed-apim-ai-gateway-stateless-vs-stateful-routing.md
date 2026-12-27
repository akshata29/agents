---
id: "0002"
title: "Governed APIM AI Gateway Separating Stateless Inference Pools from Sticky Stateful Project and MCP Planes"
status: "accepted"
date: "2026-12-16"
proposed_date: "2026-12-16"
accepted_date: "2026-12-16"
deciders:
  - "Customer Engineering and FinOps Lead"
  - "Squad Council (System Architecture Reviewer, Security, Privacy, RAI, Cost Manager)"
  - "Squad Azure Architect"
consulted:
  - "Squad IaC Author"
  - "Security Planner"
  - "Squad Cost Manager"
  - "Squad Observability Planner"
informed:
  - "Squad Implementor"
  - "Squad Deployer"
affected_components:
  - "accelerator_common/foundry"
  - "accelerator_common/mcp"
  - "finagent_dynamic_app/backend/app/maf/agent_factory.py"
  - "infra/bicep/accelerators/modules/apim/main.bicep"
  - "infra/bicep/accelerators/modules/apim/policies/foundry-openai-v1.policy.xml"
  - "infra/bicep/accelerators/modules/apim/policies/foundry-projects-v2.policy.xml"
  - "infra/bicep/accelerators/modules/apim/policies/mcp-gateway.policy.xml"
  - "scripts/test_apim_policy.ps1"
effort: "L"
tags:
  - "asr-02"
  - "apim"
  - "ai-gateway"
  - "seam-s-02"
  - "seam-s-13"
  - "seam-s-25"
  - "d15"
supersedes: null
superseded-by: null
related:
  - path: "docs/architecture/2026-12-16-council-architecture-review.md"
    relation: "influenced-by"
    note: "Defines Option T3a, Disposition R3, and Condition C-03 reconciling S-02, S-13, and S-25 policy drift."
  - path: "docs/architecture/model-deployment-inventory.md"
    relation: "influenced-by"
    note: "Records confirmed D15 StandardV2 APIM SKU decision and 6 canonical MODEL_* role aliases (D5)."
  - path: ".copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md"
    relation: "informational"
    note: "Confirms Bicep compilation and 73/73 offline APIM policy contract assertions in DL-13."
  - path: "docs/architecture/adr/ADR-0005-caldova-policy-aligned-eastus2-westcentralus-region-pairing.md"
    relation: "influenced-by"
    note: "Binds Priority-1 primary backend to eastus2 and Priority-2 stateless failover to westcentralus."
asr_triggers:
  - kind: "availability"
    evidence: "docs/architecture/2026-12-16-council-architecture-review.md (WAF Reliability, T3a, S-25, PL-11)"
    note: "Prevents cross-region 404 errors by isolating stateless store=false pools from sticky project state."
  - kind: "security"
    evidence: "docs/architecture/2026-12-16-council-architecture-review.md (WAF Security, S-02, S-13) and COND-RAI-08"
    note: "Enforces Entra JWT claims, Prompt Shields across LLM and MCP routes, and zero cross-user cache leakage."
  - kind: "cost"
    evidence: "docs/architecture/model-deployment-inventory.md (Section 6, D15)"
    note: "Selects APIM StandardV2 as dev and prod default, avoiding ~$2.1k/mo per-unit PremiumV2 delta unless required."
  - kind: "performance"
    evidence: "docs/architecture/2026-12-16-council-architecture-review.md (C-03) and DL-13 APIM policies"
    note: "Configures SSE buffer-response=false for low-latency token streaming and bounded 5-dimension token metrics."
  - kind: "maintainability"
    evidence: "docs/architecture/accelerator-foundry-iq-target-hld-lld.md (Section 3.1-3.2, C32)"
    note: "Deletes brittle APIMHeaderInjector SDK monkey-patches in favor of clean path-prefixed API planes."
success_criteria:
  - metric: "Offline APIM XML policy contract verification"
    target: "73/73 assertions pass across S-02 allowlist, S-13 cache vary-by/OBO-off, S-25 store=false & SSE non-buffering"
    measurement_window: "Every CI run and Gate G1 static check"
    source: "scripts/test_apim_policy.ps1 -OfflineValidate"
  - metric: "Custom token metric time-series cardinality in Application Insights"
    target: "<= 800 active time series in AcceleratorLLM namespace (hard Azure Monitor cap: 1,000)"
    measurement_window: "Continuous 24-hour rolling window in dev, stg, and prod"
    source: "Application Insights custom metrics alert on AcceleratorLLM (<=5 bounded dimensions)"
  - metric: "Gateway coverage of runtime LLM and MCP traffic"
    target: "100% of /foundry/openai/v1/*, /foundry/api/projects/*, and /mcp/* calls traverse APIM with 0 direct bypasses"
    measurement_window: "Gate G2/G3 integration and Prompt Shield verification"
    source: "scripts/test_apim_policy.ps1 -Environment dev and codebase removal of APIMHeaderInjector"
---

# ADR-0002: Governed APIM AI Gateway Separating Stateless Inference Pools from Sticky Stateful Project and MCP Planes

## Context

Legacy gateway configurations in this repository accumulated critical reliability and security regressions (`C29`, `C30`, `C32`–`C36`, `EC-28`): `APIMHeaderInjector` in `finagent_dynamic_app` monkey-patched SDK internals to bypass APIM on 100% of OpenAI runtime inference calls; `astaieus-policy-updated.xml` removed load-balanced backend pools and commented out `<llm-token-limit>`; `aad-auth.xml` checked static subscription keys rather than Entra JWTs; and pre-critique HLD sample XML (`E2` §3.4) read unvalidated client headers (`x-accelerator-app`, `x-acl-partition-hash`) while defaulting semantic caching ON. Simultaneously, Foundry Project v2 state (`agents`, `conversations`, server-stored `/responses`) is single-region (`PL-11`), meaning indiscriminate cross-region failover corrupts stateful turns with HTTP `404`.

> "`E1` (`P01-T04`, `S-25`) rightly restricts cross-region circuit-breaker failover (`eastus` -> `westus3`) to `/foundry/openai/v1/*` and keeps `/foundry/api/projects/*` sticky retry-only (`PL-11`). **Residual gap:** `E2` §3.3 routes `POST /foundry/openai/v1/responses` to `foundry-inference-pool`. OpenAI v1 `/responses` is only stateless when `store=false` and no `previous_response_id`/`conversation` ID is sent; otherwise failover to `westus3` fails with `404` on server-held state." — `docs/architecture/2026-12-16-council-architecture-review.md` (WAF Reliability)
>
> "**C-03 (`G1` — Reconcile APIM Bicep Policies with `S-02`/`S-13` & `/responses` State Rule):** Author `infra/bicep/accelerators/modules/apim/policies/*.policy.xml` per `E1` (`S-02`, `S-13`, `S-25`), overriding `E2` §3.4 XML drift: derive `AcceleratorApp` from validated JWT `appid`, allow-list `x-model-role` to 6 values, default semantic cache OFF for any OBO/protected-corpus turn (partitioned by JWT `tid`+`oid`, never client headers), configure SSE `buffer-response="false"`, and enforce `store=false` on `/foundry/openai/v1/responses` calls routed to `foundry-inference-pool`." — `docs/architecture/2026-12-16-council-architecture-review.md` (`C-03`)
>
> "**`StandardV2` APIM confirmed for `dev`** (`apim-accel-dev-eus2` in `rg-ai-accel-dev-eus2`, providing VNet outbound integration + Private Link target parity), and **`StandardV2` confirmed as `prod` default** unless customer network security mandates private VNet inbound injection (`PremiumV2`, ~`+$2.1k/mo` per unit delta) before `P06-T01` (record trade-off in `ASR-02` ADR)." — `docs/architecture/model-deployment-inventory.md` (§6, `D15`)

## Decision Drivers

* **D-01 — Eliminate Gateway Bypass & Enforce Zero-Secret Auth (`FR-001`, `C32`, `COND-RAI-08`):** Route 100% of model inference, Foundry Project v2 operations, and MCP 2.x tool calls through APIM using Entra JWT validation inbound (`Gateway.Invoke` / `MCP.Invoke` `<required-claims>`) and Managed Identity (`https://ai.azure.com/`) outbound (`docs/architecture/accelerator-foundry-iq-target-hld-lld.md`, §3.1–§3.2).
* **D-02 — Stateless Failover Resilience Without Stateful 404 Corruption (`S-25`, `PL-11`):** Provide automatic Priority-1 (`eastus2`) to Priority-2 (`westcentralus`) circuit-breaker failover on `429`/`5xx` for stateless inference while keeping single-region project/conversation planes sticky (`docs/architecture/2026-12-16-council-architecture-review.md`, `T3a`).
* **D-03 — Telemetry Cardinality & Tenant Cache Isolation (`S-02`, `S-13`):** Bound custom token metric dimensions below Azure Monitor's 1,000-series ceiling per `telemetry-foundations` cardinality discipline, and prevent cross-user/cross-ACL semantic-cache poisoning (`docs/architecture/2026-12-16-council-architecture-review.md`, WAF Security).
* **D-04 — FinOps Tier Parity (`D15`):** Support `llm-*` policies and VNet outbound Private Link routing without paying the `~$2.1k/mo` `PremiumV2` inbound-VNet premium unless explicitly mandated for `prod` (`docs/architecture/model-deployment-inventory.md`, §6 `D15`).

## Considered Options

* **Option 1 (`T3a` Revised — `StandardV2` Split-Plane AI Gateway with `S-02`, `S-13`, `S-25` Policies):** Deploy APIM `StandardV2` (`SystemAssigned, UserAssigned` identity) with three segregated path prefixes: (a) `/foundry/openai/v1/*` on circuit-broken `foundry-inference-pool` enforcing `store=false` on `/responses`, `S-02` JWT `appid` + 6-role allowlist, `S-13` default-OFF JWT-partitioned semantic cache, and SSE `buffer-response="false"`; (b) `/foundry/api/projects/*` on sticky single-region `foundry-project-backend` (retry-only, zero cache); and (c) `/mcp/*` with `MCP.Invoke`, Prompt Shields, and zero cache.
* **Option 2 (`T3b` — Unified Multi-Region Backend Pool Across All Foundry Routes on `PremiumV2`):** Route both `/foundry/openai/v1/*` (without `store=false` enforcement) and `/foundry/api/projects/*` to a cross-region load-balanced pool with opt-out semantic caching on `PremiumV2` across environments.
* **Option 3 (`T3c` — Retain Direct Foundry SDK Calls with Client-Side `APIMHeaderInjector`):** Route control-plane CRUD via APIM while sending runtime OpenAI/Responses calls directly from ACA/Hosted Agents to Foundry Private Endpoints.

## Decision Outcome

Chosen option: **Option 1 (`T3a` Revised — `StandardV2` Split-Plane AI Gateway with `S-02`, `S-13`, `S-25` Policies)**, because it restores centralized Prompt Shields, `llm-token-limit`, and regional `429`/`5xx` failover for stateless inference while guaranteeing zero cross-region state `404`s (`S-25`), zero cross-user semantic-cache leakage (`S-13`), bounded metric cardinality (`S-02`), and right-sized `StandardV2` spend (`D15`).

| Decision Driver | Option 1: `StandardV2` Split-Plane Gateway (`T3a`) | Option 2: Unified Cross-Region Pool + `PremiumV2` (`T3b`) | Option 3: Direct Foundry + `APIMHeaderInjector` (`T3c`) |
|---|---|---|---|
| **D-01: Full Governance & Zero Bypass** | **Satisfied** — 100% LLM + `/mcp/*` governed by JWT `<required-claims>`, `llm-token-limit`, and Prompt Shields. | **Satisfied** — Full gateway coverage, but unvalidated cache/state rules create new hazards. | **Unsatisfied** — Runtime inference bypasses APIM quotas and Prompt Shields (`C32`). |
| **D-02: Failover vs. State Safety (`S-25`)** | **Satisfied** — Stateless `/openai/v1/*` (`store=false`) fails over `eastus2` -> `westcentralus`; `/api/projects/*` stays sticky. | **Unsatisfied** — Cross-region failover on server-held `/responses` or `/projects/*` fails with `404` (`PL-11`). | **Unsatisfied** — Single-endpoint pinning with no gateway circuit breaker (`C33`). |
| **D-03: Metric Cardinality & Cache Isolation** | **Satisfied** — JWT `appid` + 6-value `ModelRole` allowlist (~648 series); cache default-OFF & `<vary-by>` JWT `tid`+`oid`. | **Unsatisfied** — Opt-out cache and header-derived dimensions risk cross-user leaks and >1,000 metric series. | **Unsatisfied** — No centralized token metric namespace or shared semantic cache. |
| **D-04: FinOps Tier Efficiency (`D15`)** | **Satisfied** — `StandardV2` provides VNet outbound to Private Endpoints in `dev`/`prod` without `+$2.1k/mo` delta. | **Unsatisfied** — Adds `~$2.1k/mo` per unit fixed floor before inbound private gateway is required. | **Accepted-Tradeoff** — Lowest gateway cost, but unacceptable security/governance regression. |

### Consequences

* **Good**, because `APIMHeaderInjector`, `apim_agent_client.py`, and `apim_client.py` are eliminated, decoupling application code from private SDK internals while propagating W3C `traceparent` (`trace_id`/`span_id`) end-to-end (`telemetry-foundations`).
* **Good**, because `S-02` restricts `ModelRole` to the 6 canonical values (`MODEL_PLANNER`, `MODEL_SPECIALIST`, `MODEL_SYNTHESIZER`, `MODEL_FAST`, `MODEL_ROUTER`, `MODEL_EMBEDDING`, else `unspecified`), keeping `AcceleratorLLM` `llm-emit-token-metric` (`<=5` dimensions) well under the 1,000-series cap.
* **Good**, because `S-13` defaults Azure Managed Redis (`Balanced_B1`, creation-time `RediSearch`, `accessKeysAuthentication: 'Disabled'`) semantic caching OFF on all OBO/protected/tool turns and keys eligible lookups strictly on validated JWT `tid` + `oid`.
* **Bad**, because stateful Foundry Project v2 operations (`/foundry/api/projects/*`) remain single-region (`eastus2`, retry-only) until Microsoft Foundry provides cross-region project state replication (`PL-11`).
* **Bad**, because `StandardV2` exposes a public gateway VIP protected by TLS 1.3 and Entra `<validate-azure-ad-token>` (`Gateway.Invoke` / `MCP.Invoke`); if customer security mandates private VNet inbound injection before `P06-T01`, upgrading to `PremiumV2` adds `~$2.1k/mo` per unit (`D15`).

### Confirmation

* **Static Policy Contract Gate (`G1` — Verified in `DL-13`):** `pwsh -NoProfile -File scripts/test_apim_policy.ps1 -OfflineValidate` passed **73/73 assertions**, verifying XML well-formedness, `Gateway.Invoke`/`MCP.Invoke` claims, 200-random-header `S-02` role fuzzing -> 6 values, `S-13` OBO cache bypass + JWT `tid`/`oid` `<vary-by>`, `S-25` `store=false` rewrite + `buffer-response="false"`, and `https://ai.azure.com/` MI authentication.
* **Live Smoke & Latency Baseline (`G1`/`G2`):** Post-deploy `scripts/test_apim_policy.ps1 -Environment dev` validates stateful vs. stateless routing and establishes per-turn `llm-content-safety` + gateway latency baselines ahead of `NFR-008` (`p95 <= 1.25x`).

## Pros and Cons of the Options

### Option 1: `StandardV2` Split-Plane AI Gateway with `S-02`, `S-13`, and `S-25` Policies (`T3a` Revised)

Separates `/foundry/openai/v1/*` (stateless `store=false` cross-region pool), `/foundry/api/projects/*` (sticky single-region project backend), and `/mcp/*` (Streamable HTTP MCP gateway) on APIM `StandardV2`.

* **Good**, because circuit breakers (`3x` `429`/`500-599` in `PT1M`, `acceptRetryAfter: true`) transparently fail stateless `FoundryChatClient` / `AsyncOpenAI` calls from `eastus2` to `westcentralus` while client-held `AgentSession` / Cosmos DB checkpoints preserve continuity.
* **Good**, because APIM `SystemAssigned` MI satisfies `llm-semantic-cache-lookup`'s mandatory `embeddings-backend-auth="system-assigned"` requirement while `uami-apim` authenticates to Foundry (`https://ai.azure.com/`), Content Safety, and internal MCP (`ARCH-05`).
* **Neutral**, because `deployManagedRedis` is parameterized in Bicep so `dev` can validate policies with or without standing up `Balanced_B1` Redis (`DL-13`).
* **Bad**, because inbound + sliding-window outbound `llm-content-safety` (`window-size="1000"`) adds per-turn gateway latency that must be monitored against `NFR-008`.

### Option 2: Unified Cross-Region Pool Across All Foundry Routes on `PremiumV2` (`T3b`)

Pools all Foundry routes across primary and secondary regions on `PremiumV2` with opt-out semantic caching (`E2` §3.4 pre-critique draft).

* **Good**, because counter-evidence in `E2` §3.5 highlights that `PremiumV2` provides full private VNet inbound injection (`snet-apim`), Availability Zones, and multi-region gateway units.
* **Bad**, because failing over stateful `/api/projects/*` or `store=true` `/responses` requests to `westcentralus` breaks immediately with `404` on missing thread/response IDs (`PL-11`).
* **Bad**, because opt-out semantic caching keyed on client-supplied headers allows spoofed `x-acl-partition-hash` values to leak protected context across users (`S-13`).

### Option 3: Direct SDK-to-Foundry Calls with Client-Side `APIMHeaderInjector` (`T3c`)

Keeps the legacy `finagent_dynamic_app` pattern where runtime OpenAI traffic bypasses APIM and hits Foundry endpoints directly.

* **Good**, because eliminating the gateway hop shaves milliseconds off raw model TTFB and avoids APIM SKU base charges.
* **Bad**, because monkey-patching `AzureAIClient.initialize_client` breaks across `agent-framework-foundry>=2.1.0` upgrades and leaves runtime prompts/MCP tools unshielded (`C32`, `COND-RAI-08`).

## Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    Callers["ACA Apps | M365 Host | Hosted Agents<br/>(Bearer Entra JWT + x-model-role)"] --> APIM["APIM StandardV2 (apim-accel-*-eus2)<br/>validate-azure-ad-token + Prompt Shield + S-02 Metrics"]
    APIM -->|"/foundry/openai/v1/*<br/>S-25: store=false + S-13 Cache Guard<br/>SSE buffer-response=false"| Pool["foundry-inference-pool<br/>(Circuit Breaker: 3x 429/5xx, Retry-After)"]
    Pool -->|"Priority 1"| Pri["aif-accel-*-eus2 (eastus2)<br/>/openai/v1"]
    Pool -.->|"Priority 2 Failover (stg/prod)"| Sec["aif-accel-*-wcus (westcentralus)<br/>/openai/v1"]
    APIM -->|"/foundry/api/projects/*<br/>Sticky Retry-Only, Zero Cache"| Proj["aif-accel-*-eus2<br/>/api/projects/{projectName}"]
    APIM -->|"/mcp/* (MCP.Invoke)<br/>Prompt Shield, Zero Cache"| MCP["ca-finagent-mcp-yahoo<br/>Streamable HTTP /mcp"]
    APIM <-->|"Optional S-13 Lookup/Store<br/>(System-Assigned MI Embeddings)"| Redis["Azure Managed Redis<br/>(Balanced_B1 + RediSearch)"]
```

## Risks and Mitigations

| Risk | Likelihood | Impact | Mitigation | Owner |
|---|---|---|---|---|
| Caller sends `previous_response_id` or `store=true` on `/foundry/openai/v1/responses` | Medium | High | Policy `foundry-openai-v1.policy.xml` enforces `store=false` on pooled `/responses` calls and `FoundryRuntimeFactory` keeps state in client `AgentSession`/Cosmos (`C-03`). | Squad IaC Author & Squad Implementor |
| Unbounded `x-model-role` headers exhaust the 1,000 active time-series limit | Medium | Medium | APIM policy normalizes `x-model-role` against the 6-value allowlist (`MODEL_*`, fallback `unspecified`) and derives `accelApp` from JWT `appid` (`S-02`). | Squad IaC Author |
| Synchronous `llm-content-safety` + Redis lookup breaches `p95 <= 1.25x` latency budget | Low | Medium | Baseline APIM policy overhead at `G1`/`G2`, disable semantic cache on non-eligible routes, and stream SSE with `buffer-response="false"`. | Squad Observability Planner & Implementor |
| Customer network security mandates private VNet inbound on APIM before `prod` | Medium | Medium | Parameterize APIM SKU in Bicep so `prod` can promote from `StandardV2` to `PremiumV2` (`snet-apim` `/26` already sized) upon `D15-prod` budget sign-off. | Squad Cost Manager & Squad IaC Author |

## Rollback / Exit Strategy

* **Policy Rollback:** Root legacy `astaieus-policy*.xml` files remain untouched in the repository until `G6` (`P06-T04`), and Bicep policy bindings in `infra/bicep/accelerators/modules/apim/policies/*.policy.xml` can be rolled back atomically via revisioned ARM deployment.
* **Semantic Cache Kill-Switch:** Setting `deployManagedRedis = false` or toggling the APIM named-value cache flag bypasses `llm-semantic-cache-lookup`/`store` immediately while `<rate-limit-by-key>` (`120` calls/`60s` per `callerAppId`) protects Foundry backends during cache maintenance.

## Affected Components

* `infra/bicep/accelerators/modules/apim/main.bicep` and `policies/{foundry-openai-v1,foundry-projects-v2,mcp-gateway}.policy.xml`.
* `accelerator_common/foundry/` (`FoundryRuntimeFactory`, `ModelAliasResolver`) and `accelerator_common/mcp/` (`StreamableHTTPMCPRegistry`).
* `finagent_dynamic_app/backend/app/maf/agent_factory.py` (removal of `APIMHeaderInjector`), `deep_research_app/backend/`, `advisor_productivity_app/backend/`, and `scripts/test_apim_policy.ps1`.

## More Information

* **Periodic Review Trigger:** Revisit before `P06-T01` production cutover to finalize `D15-prod` (`StandardV2` vs. `PremiumV2` inbound VNet requirement) and whenever Microsoft Foundry introduces multi-region stateful `/api/projects/*` replication (`PL-11`).
* **Upstream Evidence:** `docs/architecture/2026-12-16-council-architecture-review.md` (`ASR-02`, `T3a`, `R3`, `C-03`), `docs/architecture/model-deployment-inventory.md` (`D5`, `D15`), and `.copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md` (`DL-13`).

> [!CAUTION]
> **Disclaimer:** This agent is an assistive tool only. It does not provide legal, regulatory, architectural, or compliance advice and does not replace architecture review boards, design authorities, technical leadership, legal counsel, or other qualified human reviewers. The output consists of suggested decisions, considered options, consequences, and lineage metadata to support a user's own architecture decision-making. All Architecture Decision Records, supersession lineage, ASR trigger evaluations, and handoff work items generated by this tool must be independently reviewed and validated by appropriate architecture and engineering reviewers before adoption. Outputs from this tool do not constitute architectural approval, design sign-off, or compliance certification.
