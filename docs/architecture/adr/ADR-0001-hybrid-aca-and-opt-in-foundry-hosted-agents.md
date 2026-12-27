---
id: "0001"
title: "Hybrid Azure Container Apps Runtime Shells with M365 Path A Baseline and Opt-In Foundry Hosted Agents"
status: "accepted"
date: "2026-12-16"
proposed_date: "2026-12-16"
accepted_date: "2026-12-16"
deciders:
  - "Customer Engineering and Architecture Lead"
  - "Squad Council (System Architecture Reviewer, Security, Privacy, RAI, Cost Manager)"
  - "Squad Azure Architect"
  - "Squad M365 Agent Architect"
consulted:
  - "Squad Modernization Planner"
  - "Squad Challenger"
  - "Security Planner"
informed:
  - "Squad Implementor"
  - "Squad IaC Author"
  - "Squad Deployer"
affected_components:
  - "accelerator_common"
  - "finagent_dynamic_app/backend"
  - "finagent_dynamic_app/m365"
  - "deep_research_app/backend"
  - "advisor_productivity_app/backend"
  - "infra/bicep/accelerators/modules/containerapps/main.bicep"
  - "infra/bicep/accelerators/modules/foundry/main.bicep"
  - "infra/bicep/accelerators/modules/network/main.bicep"
effort: "L"
tags:
  - "asr-01"
  - "compute-hosting"
  - "container-apps"
  - "foundry-hosted-agents"
  - "m365-agents-sdk"
supersedes: null
superseded-by: null
related:
  - path: "docs/architecture/2026-12-16-council-architecture-review.md"
    relation: "influenced-by"
    note: "Ratifies Option T5a and Disposition R5 for hybrid ACA shells, M365 Path A, and gated Hosted Agents."
  - path: "docs/architecture/m365-workiq-channel-readiness.md"
    relation: "influenced-by"
    note: "Establishes M365 Path A vs Path B capability matrix, Adaptive Card v1.5 HITL, and Claim citation limits."
  - path: "docs/architecture/adr/ADR-0003-zero-secret-identity-explicit-agent-rbac-and-pii-vault-isolation.md"
    relation: "influences"
    note: "Hosted Agent opt-in depends on explicit two-phase hostedAgentPrincipalIds RBAC grants."
  - path: "docs/architecture/adr/ADR-0005-caldova-policy-aligned-eastus2-westcentralus-region-pairing.md"
    relation: "influenced-by"
    note: "Creation-time snet-foundry-agents delegation and eastus2 co-location govern network injection."
asr_triggers:
  - kind: "availability"
    evidence: "docs/architecture/2026-12-16-council-architecture-review.md (T5a, R5, C-06)"
    note: "Production runtime must stay on GA packages and avoid 240s gateway stream timeouts on 60-minute workflows."
  - kind: "security"
    evidence: "docs/architecture/m365-workiq-channel-readiness.md (M365-EC-06) and Council security G5 (EC-34)"
    note: "Preserves Foundry publicNetworkAccess Disabled and blocks unscreened Hosted Agent Invocations protocol."
  - kind: "maintainability"
    evidence: "docs/architecture/2026-12-16-council-architecture-review.md (C-02, T1a)"
    note: "Isolates Microsoft Agents SDK behind [m365] and RC hosting packages behind [hosted-responses] extras."
  - kind: "evolvability"
    evidence: "docs/architecture/accelerator-foundry-iq-target-hld-lld.md (Section 5.2, ARCH-03)"
    note: "Pre-provisions immutable snet-foundry-agents VNet injection at Foundry creation so pilots require no rebuild."
success_criteria:
  - metric: "GA dependency purity on default container images"
    target: "Zero 1.0.0rc1 hosting or pyrit wheels installed in production ACA images when FEATURE_HOSTED_AGENTS=false"
    measurement_window: "Every CI build and Gate G1/G2 verification"
    source: "scripts/verify_maf_surface.py and constraints-maf128.txt"
  - metric: "Bicep static compilation and VNet delegation readiness"
    target: "az bicep build exits 0 with snet-foundry-agents (10.20.3.0/24) delegated and dev ACA minReplicas set to 0"
    measurement_window: "Gate G1 infrastructure validation"
    source: "infra/bicep/accelerators/modules/containerapps/main.bicep and modules/network/main.bicep"
  - metric: "M365 Path A citation and HITL non-repudiation compliance"
    target: "100% of cited equity turns emit AIEntity plus <=20 Claim citations and bind approvals via backend_validated_jwt"
    measurement_window: "Gate G3 and Gate G5 integration test suites"
    source: "finagent_dynamic_app/backend/tests/test_m365_host.py"
---

# ADR-0001: Hybrid Azure Container Apps Runtime Shells with M365 Path A Baseline and Opt-In Foundry Hosted Agents

## Context

Upgrading `finagent_dynamic_app` (including `finagent_dynamic_app/m365`), `deep_research_app`, `advisor_productivity_app`, and `patterns/` to Microsoft Agent Framework (MAF) 1.28 GA and Microsoft Foundry v2 requires resolving two independent hosting axes: (1) **core application and workflow compute** (Azure Container Apps vs. Foundry Hosted Agents), and (2) **Microsoft Teams and Microsoft 365 Copilot channel delivery** (Path A custom engine host vs. Path B Foundry direct publish). Each accelerator combines stateful or real-time web capabilities—React SPAs, Azure Web PubSub event streams, low-latency Speech WebSockets with session affinity, 60-minute checkpointed research fan-out, and MCP 2.x Streamable HTTP—with strict Financial Services controls (`ga_core_plus_flagged_preview`, Private Link isolation, verifiable citations, and human-in-the-loop approvals).

> "Core production topology uses **GA** Azure & Foundry capabilities (`agent-framework-core==1.28.0`, `agent-framework-foundry>=2.1.0,<3`, `azure-ai-projects>=2.12.0,<3`...) Preview/RC features (MAF Hosted Agent packages `1.0.0rc1`...) are isolated behind optional extras and `FEATURE_*` flags (`false` by default)." — `docs/architecture/accelerator-foundry-iq-target-hld-lld.md` (§1)
>
> "**NOT Supported:** Microsoft Learn explicitly documents: *'Published agents don't support citations'* (`publish-copilot-virtual-network#limitations`)... Learn states M365/Teams channel traffic **does not use Private Link**; it requires enabling `enable_m365_public_endpoint` (source-IP-filtered public Activity Protocol route) on the Foundry project!" — `docs/architecture/m365-workiq-channel-readiness.md` (§2.2, `M365-EC-06`)
>
> "Foundry Hosted Agent VNet injection (`snet-foundry-agents`, avoiding `192.168.0.0/24`) and Azure Managed Redis `RediSearch` module are immutable creation-time properties" — `docs/architecture/2026-12-16-council-architecture-review.md` (`CTX-04`)
>
> "**R8:** Hosted Agents in production prior to `OQ1` & `D1` resolution (`P05-T03`) | `deferred` | Keep `FEATURE_HOSTED_AGENTS=false` in staging/production until customer accepts RC `1.0.0rc1` terms (`D1`) and `OQ1` identity/RBAC behavior is sandbox-verified (`CP-4`)." — `docs/architecture/2026-12-16-council-architecture-review.md` (Reviewer Disposition)

## Decision Drivers

* **D-01 — GA Production Runtime Stability (`ga_core_plus_flagged_preview`):** Default production containers must run 100% GA packages (`agent-framework-core==1.28.0`, `microsoft-agents-hosting-aiohttp>=1.11.0,<2`) while isolating RC hosting dependencies (`1.0.0rc1`) behind customer gate `D1` (`docs/architecture/2026-12-16-council-architecture-review.md`, Decision Drivers).
* **D-02 — Interactive WebSocket, Speech & Long-Running Stream Fidelity:** `advisor_productivity_app` requires session-affinitized real-time audio WebSockets, `finagent_dynamic_app` streams live events over Web PubSub, and `deep_research_app` executes up to 60-minute fan-out runs that exceed 240-second synchronous gateway/channel limits (`docs/architecture/2026-12-16-council-architecture-review.md`, WAF Reliability & Performance).
* **D-03 — Regulated Citations, Adaptive Card v1.5 HITL & Private Link Posture:** Equity and advisory channels require `<=20` `Claim` citations (`iq.citation.v1`), multi-step Adaptive Card v1.5 approvals bound to Entra `aad_object_id`, and `publicNetworkAccess: 'Disabled'` on Foundry accounts (`docs/architecture/m365-workiq-channel-readiness.md`, §1.6, §2.2; `D6`, `COND-RAI-09`).
* **D-04 — Creation-Time VNet Evolution Without Rebuild (`CTX-04`, `ARCH-03`):** Because Foundry Standard/Hosted Agent subnet injection (`snet-foundry-agents`) cannot be retrofitted post-creation, infrastructure must reserve the delegated subnet upfront while keeping compute cost near zero when idle (`docs/architecture/accelerator-foundry-iq-target-hld-lld.md`, §5.2).
* **D-05 — Blast-Radius & Dependency Isolation (`NFR-010`, `C-02`):** Lightweight channel containers (`ca-finagent-m365`, `0.5 vCPU / 1 GiB`) must not pull analytics wheels (`pandas`, `ta`), and non-M365 backends must have zero import coupling to `microsoft_agents` (`docs/architecture/2026-12-16-council-architecture-review.md`, `C-02`).

## Considered Options

* **Option 1 (`T5a` — Hybrid ACA Shells + M365 Path A Primary + Opt-In Foundry Hosted Agents):** Run all five interactive/MCP runtime shells on Azure Container Apps (`snet-aca`), standardize Teams/M365 Copilot cited/HITL flows on Path A (`ca-finagent-m365`), pre-wire creation-time `snet-foundry-agents` VNet injection, and gate Foundry Hosted Agents (`ResponsesHostServer` on port `8088`, `responses` protocol only) behind `FEATURE_HOSTED_AGENTS=false` (`D1`, `OQ1`) and Path B behind non-cited single-turn pilots (`D6`).
* **Option 2 (`T5b` — Foundry Hosted Agents as Primary Production Runtime):** Deploy all FinAgent, Deep Research, and Advisor agent/workflow execution directly into Foundry Hosted Agents (`:8088`) from initial cutover, retaining ACA only for static SPA assets.
* **Option 3 (`T5c` — Foundry Path B Direct M365/Teams Publish as Primary Channel):** Replace `finagent_dynamic_app/m365` with Foundry's GA `microsoft365/publish` Activity-to-Responses endpoint for Teams and Microsoft 365 Copilot delivery.

## Decision Outcome

Chosen option: **Option 1 (`T5a` — Hybrid ACA Shells + M365 Path A Primary + Opt-In Foundry Hosted Agents)**, because it is the only architecture that satisfies `ga_core_plus_flagged_preview` (`CTX-03`), preserves `publicNetworkAccess: 'Disabled'` on Foundry (`M365-EC-06`), delivers Adaptive Card v1.5 HITL approvals and `Claim` citations (`D6`, `COND-RAI-09`), and pre-allocates immutable `snet-foundry-agents` VNet injection (`CTX-04`) so Hosted Agents can be enabled per workload once `D1` and `OQ1` close.

| Decision Driver | Option 1: Hybrid ACA + Path A + Opt-In Hosted (`T5a`) | Option 2: Hosted Agents Primary (`T5b`) | Option 3: Path B Direct Publish Primary (`T5c`) |
|---|---|---|---|
| **D-01: GA Runtime Posture** | **Satisfied** — 100% GA base; RC `1.0.0rc1` isolated behind `[hosted-responses]` & `FEATURE_HOSTED_AGENTS=false`. | **Unsatisfied** — Couples production cutover to RC `1.0.0rc1` SDKs (`EC-33`) and unverified `OQ1` flows. | **Partial** — Service is GA, but Python Hosted Agent backing remains RC (`EC-33`). |
| **D-02: Real-Time WS & 60-Min Runs** | **Satisfied** — ACA D4 profiles + session affinity for Speech WS; async Cosmos checkpoint continuation (`C-06`). | **Unsatisfied** — Sandbox lacks browser Speech WS/Web PubSub shell and hits sync stream timeouts. | **Unsatisfied** — Activity-to-Responses translation lacks streaming replies (`M365-EC-06`). |
| **D-03: Citations, HITL & Private Link** | **Satisfied** — Path A emits `<=20` `Claim` citations, Adaptive Card v1.5 HITL, FIC JWT forwarding, and keeps Foundry private. | **Partial** — Preserves Private Link, but requires `EC-34` guardrail workarounds and manual post-create RBAC. | **Unsatisfied** — Drops citations, lacks custom multi-step card HITL, and requires `enable_m365_public_endpoint`. |
| **D-04: Zero-Rebuild VNet Evolution** | **Satisfied** — Delegates `snet-foundry-agents` (`10.20.3.0/24`) at account creation; `dev` ACA scales `minReplicas: 0`. | **Satisfied** — Uses `snet-foundry-agents` immediately. | **Accepted-Tradeoff** — Requires source-IP-filtered public endpoint exception on Foundry project. |
| **D-05: Package & Image Isolation** | **Satisfied** — `[m365]` extra lazy-loaded in `accelerator_common`; dedicated `m365/Dockerfile` (`0.5 vCPU / 1 GiB`). | **Accepted-Tradeoff** — Separate per-agent images, but higher version/RBAC operational overhead. | **Satisfied** — Eliminates `ca-finagent-m365` container, at the cost of core FinServ capabilities. |

### Consequences

* **Good**, because production web apps, MCP Yahoo Finance (`ca-finagent-mcp-yahoo`), and M365 Path A (`ca-finagent-m365`) run entirely on GA SDKs (`agent-framework-core==1.28.0`, `microsoft-agents-hosting-aiohttp>=1.11.0,<2`) pinned via `constraints-maf128.txt` (`C-02`).
* **Good**, because forwarding user-bound FIC SSO/OBO JWTs from `ca-finagent-m365` to the backend achieves `identity_assurance="backend_validated_jwt"` (`C-06`, `D16`), while interim `P00`–`P04` M365 step execution fails closed (`D8`).
* **Good**, because creation-time `snet-foundry-agents` (`10.20.3.0/24`) delegation lets `finagent_dynamic_app` and `deep_research_app` pilot VM-isolated Hosted Agents (`P05-T03`) later without recreating the Foundry account.
* **Bad**, because opting into `FEATURE_HOSTED_AGENTS=true` requires maintaining both standard ACA `Dockerfile`s and `Dockerfile.hosted` (`ResponsesHostServer` on port `8088` exposing only the `responses` protocol to avoid unscreened `invocations` per `EC-34`).
* **Neutral**, because `dev` Container Apps run with `minReplicas: 0` (eliminating idle compute floor at the cost of cold-start latency in `dev`), while `prod` retains warm replicas and `D4` dedicated profiles where required (`DL-13`).

### Confirmation

* **IaC & Dependency Gates (`G0`/`G1`):** `az bicep build` validates `infra/bicep/accelerators/modules/containerapps/main.bicep` (5 Container Apps, `Return401` `authConfigs`, `minReplicas: 0` in `dev`) and `modules/foundry/main.bicep` (`snet-foundry-agents` network injection); `scripts/verify_maf_surface.py` and the `accelerator_common` acyclic layer test verify `[m365]` and `[hosted-responses]` isolation (`C-02`).
* **Runtime & Channel Gates (`G3`/`G5`):** Integration tests verify Adaptive Card v1.5 HITL persistence in `CosmosAgentsStorage`, immutable follow-up messages mitigating Copilot Chat card-reopen resets (`M365-EC-05`), `<=20` `Claim` citations + single root `AIEntity`, and async checkpoint continuation for long-running research (`C-06`).

## Pros and Cons of the Options

### Option 1: Hybrid ACA Shells + M365 Path A Primary + Opt-In Foundry Hosted Agents (`T5a`)

Retains five right-sized Container Apps in `snet-aca` (`ca-finagent-app`, `ca-finagent-mcp-yahoo`, `ca-finagent-m365`, `ca-deepresearch-app`, `ca-advisor-app`) as the GA baseline while provisioning `snet-foundry-agents` for opt-in Hosted Agent sandboxes.

* **Good**, because low-latency Speech WebSockets (`ca-advisor-app`), Web PubSub streaming (`ca-finagent-app`), and internal-only MCP Streamable HTTP (`ca-finagent-mcp-yahoo`) stay inside private VNet ingress (`10.20.0.0/16`).
* **Good**, because M365 Path A supports `StreamingResponse`, `Claim` citations, Adaptive Card v1.5 approvals, and keyless Single-Tenant `UserAssignedMSI` + FIC OBO (`M365-EC-01`, `M365-EC-02`).
* **Neutral**, because Path B remains available strictly for non-cited single-turn FAQ pilots (`D6`, `COND-RAI-09`) with disjoint manifest/bot GUIDs and `FixedRatio` version pinning.
* **Bad**, because teams piloting Hosted Agents in `P05-T03` must manage hash-idempotent `ensure_versioned_agent` registration (1,000-version cap `ARCH-02`) and two-phase `hostedAgentPrincipalIds` RBAC (`ADR-0003`).

### Option 2: Foundry Hosted Agents as Primary Production Runtime (`T5b`)

Runs all specialist and workflow agents inside Foundry-managed Hosted Agent VM sandboxes (`ResponsesHostServer :8088`) as the sole agent compute tier.

* **Good**, because per-agent VM sandboxes provide hardware-level execution isolation and automatic Entra Agent ID provisioning (`OQ1-EC-04`).
* **Bad**, because `agent-framework-foundry-hosting-*` is at `1.0.0rc1` (`EC-33`), violating `ga_core_plus_flagged_preview` without written `D1` preview acceptance.
* **Bad**, because Hosted `Invocations` bypass Foundry moderation unless explicitly configured (`EC-34`), 30-day session deletion (`EC-32`) conflicts with regulated audit state unless externalized to Cosmos DB, and WebSocket audio/UI shells still require ACA anyway.

### Option 3: Foundry Path B Direct M365/Teams Publish as Primary Channel (`T5c`)

Publishes Foundry Prompt or Hosted Agents directly to Teams and M365 Copilot via `microsoft365/publish` without running `ca-finagent-m365`.

* **Good**, because counter-evidence from `M365-EC-06` shows zero channel-host Python code to maintain and built-in `FixedRatio` traffic shifting across agent versions.
* **Bad**, because published agents drop all `Claim` provenance citations (`M365-EC-06`), failing FinServ research and compliance-playbook attribution requirements (`COND-RAI-09`).
* **Bad**, because M365 traffic cannot traverse Private Link and requires `enable_m365_public_endpoint` on the Foundry project, weakening the zero-public-endpoint Landing Zone posture.

## Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    WebUsers["Web Analysts & Advisors"] -->|"HTTPS / WSS + EasyAuth"| ACA["snet-aca (10.20.0.0/23)<br/>ca-finagent | ca-deepresearch | ca-advisor"]
    M365Users["Teams & M365 Copilot"] -->|"Path A Primary: Activity + FIC SSO"| M365Host["snet-aca<br/>ca-finagent-m365 (Agents SDK 1.11)"]
    M365Host -->|"Forwarded User JWT + HITL"| ACA
    ACA -->|"Internal MCP /mcp via APIM"| MCPHost["snet-aca<br/>ca-finagent-mcp-yahoo"]
    ACA -.->|"Opt-In FEATURE_HOSTED_AGENTS=true<br/>Responses API (:8088)"| Hosted["snet-foundry-agents (10.20.3.0/24)<br/>Foundry Hosted Agents (Pilot)"]
    ACA & M365Host & Hosted -->|"Bearer JWT"| APIM["snet-apim (10.20.2.0/26)<br/>APIM StandardV2 AI Gateway"]
    ACA & M365Host -->|"Keyless RBAC"| Cosmos["snet-pe (10.20.4.0/24)<br/>Cosmos DB accelerator_state"]
```

## Risks and Mitigations

| Risk | Likelihood | Impact | Mitigation | Owner |
|---|---|---|---|---|
| `CosmosAgentsStorage` import breaks non-M365 backends lacking `microsoft-agents-hosting-core` | Medium | High | Isolate `persistence/m365_storage.py` behind `accelerator_common[m365]` optional extra with lazy imports and a `G1` acyclic import test (`C-02`). | Squad Implementor |
| 60-minute `deep_research_app` runs hit 240s gateway or Hosted Agent stream timeouts | Medium | High | Configure APIM SSE `buffer-response="false"` and use async Cosmos checkpoint continuation (`workflow_run_id` 1-RU point reads) instead of single 60-minute HTTP streams (`C-05`, `C-06`). | Squad Implementor & Squad IaC Author |
| M365 Copilot Chat resets `Action.Execute` Adaptive Cards on thread reopen | High | Medium | Enforce server-side `approval_id` idempotency in `CosmosApprovalAuditStore` and emit an immutable follow-up `message` (`replyToId`) after every decision (`M365-EC-05`). | Squad Implementor |
| Unscreened Hosted Agent `Invocations` protocol bypasses moderation (`EC-34`) | Low | High | Keep `FEATURE_HOSTED_AGENTS=false` until `D1`/`OQ1` close; expose only `responses` protocol and route 100% of LLM/MCP calls through APIM Prompt Shields (`COND-RAI-08`). | Security Planner & Squad Implementor |

## Rollback / Exit Strategy

* **Hosted Agents Rollback:** Flip `FEATURE_HOSTED_AGENTS=false` in ACA configuration (zero Bicep/VNet teardown required); `FoundryRuntimeFactory` immediately routes execution back to in-process MAF 1.28 workflows on ACA revisions.
* **M365 Channel Rollback:** During `P00`–`P04`, `finagent_dynamic_app/m365` runs with fail-closed step approval (`D8`) and the `P02-T07` shim; if a `P05-T01` revision regresses, ACA single-click revision traffic shift restores the prior image while preserving turn state in `accelerator_state.m365_state`.
* **Legacy Deadline Lane Rollback (`2027-01-14`):** `.venv-legacy` and servicing branch `release/legacy-2027-01` remain isolated from `main` through Wave 2 (`2027-04-09`, `C-01`).

## Affected Components

* `accelerator_common/pyproject.toml` and `accelerator_common/persistence/m365_storage.py` (`[m365]` and `[hosted-responses]` optional extras).
* `finagent_dynamic_app/backend/`, `finagent_dynamic_app/m365/{host,packaging,Dockerfile}`, `deep_research_app/backend/`, and `advisor_productivity_app/backend/`.
* `infra/bicep/accelerators/modules/containerapps/main.bicep`, `modules/foundry/main.bicep`, and `modules/network/main.bicep`.

## More Information

* **Periodic Review Trigger:** Re-evaluate this ADR when `agent-framework-foundry-hosting-*` reaches GA (`1.0.0`), after `OQ1` sandbox verification completes (`P05-T03`), or if Microsoft Foundry adds Private Link + citation support to Path B M365 publishing.
* **Upstream Evidence:** `docs/architecture/2026-12-16-council-architecture-review.md` (`ASR-01`, `T5a`, `R5`, `R8`, `C-02`, `C-06`), `docs/architecture/m365-workiq-channel-readiness.md`, and `.copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md`.

> [!CAUTION]
> **Disclaimer:** This agent is an assistive tool only. It does not provide legal, regulatory, architectural, or compliance advice and does not replace architecture review boards, design authorities, technical leadership, legal counsel, or other qualified human reviewers. The output consists of suggested decisions, considered options, consequences, and lineage metadata to support a user's own architecture decision-making. All Architecture Decision Records, supersession lineage, ASR trigger evaluations, and handoff work items generated by this tool must be independently reviewed and validated by appropriate architecture and engineering reviewers before adoption. Outputs from this tool do not constitute architectural approval, design sign-off, or compliance certification.
