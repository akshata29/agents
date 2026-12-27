---
id: "0004"
title: "Pluggable IQ Gateway with Fail-Closed Query ACLs, Explicit Data Boundaries, and Deterministic Financial/Suitability Separation"
status: "accepted"
date: "2026-12-16"
proposed_date: "2026-12-16"
accepted_date: "2026-12-16"
deciders:
  - "Customer Security, Privacy, Compliance, and RAI Lead"
  - "Squad Council (System Architecture Reviewer, Security, Privacy, RAI, Cost Manager)"
  - "Squad Azure Architect"
  - "Squad M365 Agent Architect"
consulted:
  - "Security Planner"
  - "Privacy Planner"
  - "RAI Planner"
  - "Squad Data Scientist"
informed:
  - "Squad Implementor"
  - "Squad IaC Author"
  - "Squad Prompt Engineer"
affected_components:
  - "accelerator_common/iq"
  - "accelerator_common/privacy"
  - "finagent_dynamic_app/backend"
  - "finagent_dynamic_app/m365"
  - "deep_research_app/backend"
  - "advisor_productivity_app/backend"
  - "infra/bicep/accelerators/modules/search/main.bicep"
  - "infra/bicep/accelerators/modules/foundry/main.bicep"
effort: "L"
tags:
  - "asr-04"
  - "foundry-iq"
  - "work-iq"
  - "fabric-iq"
  - "web-iq"
  - "ec-14"
  - "responsible-ai"
  - "data-boundaries"
supersedes: null
superseded-by: null
related:
  - path: "docs/architecture/2026-12-16-council-architecture-review.md"
    relation: "influenced-by"
    note: "Ratifies Disposition R7 for flagged IQ Gateway, EC-14 fail-closed ACLs, and sequential Advisor PII gating (C-05)."
  - path: "docs/architecture/m365-workiq-channel-readiness.md"
    relation: "influenced-by"
    note: "Specifies WorkIQ.Read delegated OBO, 5-point interactive guard, and read-only MCP tool allowlist."
  - path: "docs/architecture/model-deployment-inventory.md"
    relation: "influenced-by"
    note: "Records confirmed D10 ALLOW_EXTERNAL_DATA_BOUNDARY semantics and deferred D1-D4 human gates."
  - path: "docs/architecture/adr/ADR-0003-zero-secret-identity-explicit-agent-rbac-and-pii-vault-isolation.md"
    relation: "influenced-by"
    note: "Provides FIC-backed OBO user assertions and uami-pii-vault isolation consumed by IQGateway and Advisor."
asr_triggers:
  - kind: "security"
    evidence: "docs/architecture/accelerator-foundry-iq-target-hld-lld.md (Section 4.3, EC-14) and Council security G4"
    note: "Blocks silent fail-open document leakage on missing ACL headers and strips mutating WorkIQ MCP tools."
  - kind: "compliance"
    evidence: ".copilot-tracking/squad/decisions.md (COND-RAI-01, COND-RAI-02, COND-RAI-04, COND-PRIV-02, COND-PRIV-05)"
    note: "Enforces cross-boundary gates (D2), sequential PII redaction, deterministic financial math, and affect decoupling."
  - kind: "availability"
    evidence: "docs/architecture/m365-workiq-channel-readiness.md (Section 3.6) and COND-RAI-05"
    note: "Degrades cleanly to watermarked seed/local fallbacks or deterministic abstention when consent/quotas are absent."
  - kind: "maintainability"
    evidence: "docs/architecture/accelerator-foundry-iq-target-hld-lld.md (Section 1, flagged_with_fallbacks)"
    note: "Centralizes 4 IQ adapters, citation normalization (iq.citation.v1), and audit logging in accelerator_common.iq."
success_criteria:
  - metric: "Fail-closed ACL canary and cross-boundary enforcement"
    target: "100% of FoundryIQ protected calls without valid x-ms-query-source-authorization and unattended WorkIQ/FabricIQ calls raise IQDenied"
    measurement_window: "Gate G4 integration and acl_canary.py security suite"
    source: "accelerator_common/iq tests and scripts/acl_canary.py"
  - metric: "Sequential PII redaction before LLM prompts, persistence, or outbound web queries"
    target: "0 raw PII tokens in prompts, advisor_transcripts, WebIQ queries, or OTel spans across synthetic canary corpus"
    measurement_window: "Gate G0/G1 smoke and Gate G3/G4 privacy verification"
    source: "PiiLeakage deterministic gate and telemetry-foundations 3-layer denylist tests"
  - metric: "Deterministic financial ratio accuracy and affect-suitability invariance"
    target: "100% match between Python Piotroski/Altman outputs and ScoreRecompute; 0 suitability changes across >=12 paired sentiment transcripts"
    measurement_window: "Gate G2/G3/G4 evaluation suite"
    source: "ScoreRecompute and CounterfactualFairnessInvariance test suites (COND-RAI-02, COND-RAI-04, COND-RAI-07)"
---

# ADR-0004: Pluggable IQ Gateway with Fail-Closed Query ACLs, Explicit Data Boundaries, and Deterministic Financial/Suitability Separation

## Context

Grounding across `finagent_dynamic_app` (+ `m365`), `deep_research_app`, and `advisor_productivity_app` integrates four Microsoft IQ capabilities—`FoundryIQ` (Azure AI Search Knowledge Bases `2026-10-01` GA), `WorkIQ` (`workiq.svc.cloud.microsoft/mcp`), `FabricIQ` (Fabric Data Agent / Ontology), and `WebIQ` (`api.microsoft.ai/v3`)—alongside domain financial and wealth-advisory workflows. Upstream evidence surfaced three severe architectural hazards: (1) conflicting vendor documentation on whether `FoundryIQ` fails open when a delegated user token (`x-ms-query-source-authorization`) is omitted (`EC-14`); (2) cross-compliance-boundary transit when calling M365 (`WorkIQ`), Fabric (`FabricIQ`), or external web (`WebIQ`) endpoints (`EC-15`–`EC-22`, `D2`, `D10`); and (3) Responsible AI and privacy defects in legacy orchestrators where LLMs computed financial distress/quality ratios inline (`COND-RAI-04`), ran PII redaction in parallel with LLM prompts (`COND-PRIV-02`), and coupled speech sentiment scores to product suitability filtering (`COND-RAI-02`).

> "**Fail-Closed Guard (`C4` remediation):** `FoundryIQAdapter` **must reject** calls prior to network dispatch whenever `FOUNDRY_IQ_REQUIRE_USER_ACL=true` and a valid user assertion is absent, preventing unfiltered fail-open leakage. Planner LLM must be GPT-4.1/5-series (`EC-11`)." — `docs/architecture/accelerator-foundry-iq-target-hld-lld.md` (§4.3)
>
> "Replace the template planner and `orchestration_service.py` loop with a deterministic graph, ordered so no LLM stage sees raw client text: `SpeechTranscription` → `PiiRedaction` (sequential, fail-closed, quarantine on failure; with speech-to-text and the managed PII call, the only stages allowed to see raw text) → parallel fan-out `Sentiment || Summary || Entity` on redacted text only → `RecommendationDraft` → `ComplianceApprovalExecutor` (the Recommendation Gate) → release... The deterministic suitability check stays in Python; the model explains and cites." — `.copilot-tracking/plans/2026-12-16-accelerator-maf-iq-foundry-upgrade-plan.md` (`P03-T04`)
>
> "G2/G4 (COND-RAI-01, COND-RAI-04): Refactor FinAgent ReportAgent, FundamentalsAgent, and ForecasterAgent prompts to replace unsolicited Buy/Hold/Sell price promises with evidence-attributed scenario synthesis, lock safety/disclosure blocks against optimizer edits, and move Piotroski F-Score and sector-gated Altman Z/Z'' calculations into deterministic Python shared with ScoreRecompute.; G3 (COND-RAI-02, COND-RAI-06): Hard-enforce COMPLIANCE_MODE_ENABLED and REQUIRE_RECOMMENDATION_APPROVAL in production, remove the 5-word partial-chunk recommendation trigger in advisor orchestration_service.py, and decouple speech sentiment_score/investment_readiness from product suitability filtering." — `.copilot-tracking/squad/decisions.md` (Council `rai` Conditions)

## Decision Drivers

* **D-01 — Fail-Closed Query ACLs & Indirect Prompt-Injection Defense (`EC-14`, Council `security` G4):** Prevent cross-user or cross-session document disclosure on `FoundryIQ` and screen all retrieved chunks through Azure AI Content Safety Prompt Shields `documents` arrays (`docs/architecture/2026-12-16-council-architecture-review.md`, `R7`).
* **D-02 — Explicit Data-Boundary Governance & Delegated-Only OBO (`D2`–`D4`, `D10`, `EC-16`, `EC-20`):** Enforce `ALLOW_EXTERNAL_DATA_BOUNDARY=false` in `production` (permitting ticker-only public market quotes while blocking free-text external/cross-tenant egress until `D2` sign-off) and enforce interactive-only read-only OBO for `WorkIQ` and `FabricIQ` (`docs/architecture/model-deployment-inventory.md`, §6 `D10`).
* **D-03 — Sequential Pre-LLM PII Redaction (`COND-PRIV-01`, `COND-PRIV-02`, `COND-PRIV-05`):** Guarantee that zero unredacted client transcripts or uploaded documents reach LLM prompts, outbound `WebIQ`/Tavily queries, persistent session stores, or OTel spans (`telemetry-foundations` PII-by-denylist).
* **D-04 — Deterministic Financial Arithmetic & Affect-Decoupled Suitability (`COND-RAI-01`, `COND-RAI-02`, `COND-RAI-04`, `EC-37`):** Separate deterministic quantitative math and compliance-owned suitability rules (executed in Python) from LLM narrative explanation and citation synthesis (`iq.citation.v1`), never inferring suitability from vocal or lexical affect.

## Considered Options

* **Option 1 (Chosen — Pluggable `IQGateway` with Fail-Closed ACL/Boundary Guards + Sequential PII + Deterministic Python Math/Suitability):** Centralize `FoundryIQ`, `WorkIQ`, `FabricIQ`, and `WebIQ` behind `accelerator_common.iq.IQGateway` (`flagged_with_fallbacks`), enforce pre-dispatch `EC-14` ACL/session guards and `ALLOW_EXTERNAL_DATA_BOUNDARY=false`, run sequential fail-closed `PiiRedaction` ahead of all LLM/Web stages, and execute Piotroski/Altman math and affect-decoupled suitability checks in deterministic Python.
* **Option 2 (Direct Per-App Tool Invocation + Service-Principal Fallback + Prompt-Computed Financial/Suitability Logic):** Invoke Search, MCP, and Web endpoints directly inside individual agents (falling back to app-only tokens when user assertions are absent) and rely on GPT-5.x reasoning prompts for financial ratios and suitability filtering.
* **Option 3 (FoundryIQ Managed Cross-Boundary Knowledge Sources Only):** Attach Web, WorkIQ, and OneLake/Fabric sources directly inside FoundryIQ Knowledge Bases as server-managed preview connectors rather than mediating them in `accelerator_common.iq`.

## Decision Outcome

Chosen option: **Option 1 (Pluggable `IQGateway` with Fail-Closed ACL/Boundary Guards + Sequential PII + Deterministic Python Math/Suitability)**, because it eliminates `EC-14` fail-open ACL risk, enforces `D2`/`D10` compliance boundaries and `WorkIQ.Read` least privilege in code, guarantees pre-LLM PII scrubbing (`COND-PRIV-02`), and prevents hallucinated financial ratios or affect-biased suitability recommendations (`COND-RAI-02`, `COND-RAI-04`).

| Decision Driver | Option 1: Pluggable `IQGateway` + Deterministic Python Boundaries | Option 2: Direct Calls + Prompt Math/Suitability | Option 3: FoundryIQ Attached Cross-Boundary Sources Only |
|---|---|---|---|
| **D-01: Fail-Closed ACLs & XPIA Defense** | **Satisfied** — Pre-dispatch `x-ms-query-source-authorization` + `session_id` OData filter + `acl_canary.py` + Prompt Shields. | **Unsatisfied** — Silent fail-open risk on `EC-14` when user token is absent. | **Partial** — Search ACLs apply, but attached preview sources bypass client pre-dispatch checks. |
| **D-02: Data-Boundary & OBO Governance** | **Satisfied** — `ALLOW_EXTERNAL_DATA_BOUNDARY=false` default; `WorkIQ.Read` interactive OBO allowlist; `IQ_*_ENABLED=false` until `D2`–`D4`. | **Unsatisfied** — App-only fallbacks fail on `WorkIQ`/`FabricIQ` (`EC-16`, `EC-20`) and leak free-text externally. | **Unsatisfied** — Attached Web/WorkIQ/Fabric sources leave the Azure VNet boundary implicitly (`EC-15`) and require `D1`. |
| **D-03: Sequential Pre-LLM PII Scrubbing** | **Satisfied** — Sequential `Speech -> PiiRedaction -> LLM` (`advisor`) and `pii_pipeline` scrub before `WebIQ`. | **Unsatisfied** — Parallel fan-out exposes raw PII to prompts, caches, and external search. | **Unsatisfied** — Server-to-server Web knowledge sources bypass local `pii_pipeline` query scrubbing. |
| **D-04: Deterministic Math & Suitability** | **Satisfied** — Python computes Piotroski F-Score, sector-gated Altman Z/Z'', and suitability rules; affect decoupled. | **Unsatisfied** — LLM arithmetic drift and vocal/sentiment affect bias violate `COND-RAI-02`/`04`. | **Neutral** — Orthogonal to grounding connector topology; still requires Python boundary enforcement. |

### Consequences

* **Good**, because every IQ adapter enforces a strict **Fail-Closed Security vs. Graceful Availability** invariant: missing tenant consent/entitlements (`AADSTS65001`, Copilot Credits `402`/`403`) degrade cleanly without auto-retry to watermarked `local_seed` / Doc Intelligence fallbacks or deterministic abstention (`COND-RAI-05`), whereas ACL, `oid`/`tid`, `RunMode.UNATTENDED`, mutating-tool, or boundary violations raise `IQDenied` immediately (`m365-workiq-channel-readiness.md` §3.6).
* **Good**, because `WorkIQAdapter` requests only delegated `WorkIQ.Read` (omitting `WorkIQ.Act`, `WorkIQAgent.Ask`, and broad Microsoft Graph Mail/Files/Chat scopes), blocks `create_entity`/`update_entity`/`delete_entity`/`do_action`/`call_function`, and keeps `work_iq_preview` A2A disabled (`FEATURE_WORK_IQ_PREVIEW=false`).
* **Good**, because moving Piotroski F-Score and sector-gated Altman Z/Z'' into shared Python modules (`ScoreRecompute`) and decoupling `sentiment_score`/`investment_readiness` from suitability rules eliminates numeric hallucination and affect discrimination (`COND-RAI-02`, `COND-RAI-04`, `COND-RAI-07`).
* **Good**, because every retrieval emits a PII-free `iq.audit.v1` record and normalized `CitationRecord` (`iq.citation.v1`, SAS/query tokens stripped) correlated with OTel `trace_id`/`span_id` (`telemetry-foundations`).
* **Bad**, because sequential `PiiRedaction` before parallel LLM fan-out in `advisor_productivity_app` adds one synchronous Azure AI Language PII + deterministic regex hop per utterance, and `advisor` `P02` images cannot promote to staging/prod ahead of `P03-T04` (`C-05`).
* **Neutral**, because `enableWebIq`, `IQ_WEB_ENABLED`, `IQ_WORK_ENABLED`, and `IQ_FABRIC_ENABLED` remain `false` in `prod` until human gates `D1`–`D4` and `H-1`–`H-6` are completed (`DL-01` §6).

### Confirmation

* **Security & Privacy Canaries (`G3`/`G4`):** `acl_canary.py` verifies `FoundryIQAdapter` rejects missing/mismatched `x-ms-query-source-authorization` headers and enforces server-injected `session_id` OData filters on `kb-deepresearch-protected` (with 24h Blob/Search session-upload purge per `COND-PRIV-06`); `advisor` canary verifies `SpeechServiceConnection_EnableAudioLogging=false` (`COND-PRIV-01`) and fail-closed quarantine when `PiiRedaction` fails (`COND-PRIV-02`).
* **RAI Deterministic Gates (`G2`–`G4`):** Automated tests verify 100% parity between FinAgent ratio outputs and `ScoreRecompute`, `NoGuaranteeLanguage` compliance (`COND-RAI-01`), and `CounterfactualFairnessInvariance` across `>=12` paired transcripts (`COND-RAI-07`).

## Pros and Cons of the Options

### Option 1: Pluggable `IQGateway` + Fail-Closed ACL/Boundary Guards + Deterministic Python Math/Suitability

Routes all grounding through `accelerator_common.iq` (`FoundryIQ`, `WorkIQ`, `FabricIQ`, `WebIQ`) with explicit boundary flags, pre-dispatch ACL/OBO validation, sequential PII redaction, and Python-owned quantitative/suitability logic.

* **Good**, because `FoundryIQ` stays inside the Azure VNet Private Link perimeter (`Basic` in `dev`, `S1` 2-replica in `stg`/`prod`, Search `SystemAssigned` MI granted `Cognitive Services OpenAI User` on parent Foundry `AIServices` account per `ARCH-04`).
* **Good**, because `ALLOW_EXTERNAL_DATA_BOUNDARY=false` (`D10`) cleanly permits ticker-only public market data while blocking free-text external queries in `production` unless `D2` + `H-6` are signed off.
* **Neutral**, because illustrative advisor playbooks and suitability rules are watermarked as fictional reference logic until Customer Compliance supplies production rules (`EC-37`).
* **Bad**, because maintaining four typed adapters, XPIA document screening, and fallback watermarking increases `accelerator_common` test surface area (`D9`).

### Option 2: Direct Per-App Tool Invocation + Prompt-Computed Financial/Suitability Logic

Lets each accelerator call Search, MCP, and Web APIs directly and relies on LLM reasoning prompts for financial ratios and suitability screening.

* **Good**, because counter-evidence shows fewer abstraction layers and slightly lower per-turn orchestration latency when skipping sequential pre-LLM gates.
* **Bad**, because missing delegated tokens on `FoundryIQ` risk unfiltered corpus exposure (`EC-14`), app-only fallbacks are rejected by `WorkIQ` and `FabricIQ` (`EC-16`, `EC-20`), and LLM-computed Altman/Piotroski scores or affect-weighted suitability fail FinServ auditability (`COND-RAI-02`, `COND-RAI-04`).

### Option 3: FoundryIQ Managed Cross-Boundary Knowledge Sources Only

Configures `FoundryIQ` Knowledge Bases to fan out server-side into attached Web, WorkIQ, and Fabric knowledge sources.

* **Good**, because counter-evidence shows a single Search Knowledge Base endpoint (`2026-10-01` / preview sources) can aggregate multi-source agentic retrieval plans automatically.
* **Bad**, because attached Web/WorkIQ/Fabric knowledge sources are Preview (`D1`), implicitly egress outside the Azure VNet compliance boundary (`EC-15`), and bypass application-layer `pii_pipeline` outbound scrubbing and `WorkIQ.Read` client tool allowlists.

## Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    subgraph AppWorkflow["Deterministic App & Compliance Boundaries"]
        Speech["Advisor Speech Stream<br/>(Audio Logging OFF)"] --> PiiGate["Sequential PiiRedaction<br/>(AI Language + Regex, Fail-Closed)"]
        PiiGate --> RedactedLLM["Parallel LLM Fan-Out<br/>(Sentiment | Summary | Entity)"]
        PyMath["Deterministic Python Engine<br/>Piotroski F-Score & Altman Z/Z''<br/>+ Affect-Decoupled Suitability Rules"] --> Synth["LLM Scenario & Citation Synthesis<br/>(No Buy/Hold/Sell Promises + HITL Gate)"]
        RedactedLLM --> PyMath
    end

    subgraph IQ["accelerator_common.iq: IQGateway (ALLOW_EXTERNAL_DATA_BOUNDARY=false in prod)"]
        Guard["Pre-Dispatch ACL, OBO, Mode,<br/>Boundary & Outbound PII Guard"]
        FIQ["FoundryIQ (AI Search 2026-10-01 GA)<br/>In-VNet Private Link | Fail-Closed EC-14 ACL<br/>+ session_id OData Filter"]
        WIQ["WorkIQ MCP (IQ_WORK_ENABLED=false)<br/>M365 Boundary | Interactive OBO Only<br/>WorkIQ.Read + Read-Only Tool Allowlist"]
        FabIQ["FabricIQ (IQ_FABRIC_ENABLED=false)<br/>Fabric Boundary | User OBO RLS Only"]
        WebIQ["WebIQ (enableWebIq=false)<br/>External Web | PII-Scrubbed Query + Scopes"]
        Guard --> FIQ
        Guard -.->|"Gated: D2+D3+H1..H3"| WIQ
        Guard -.->|"Gated: D1+D2+D4"| FabIQ
        Guard -.->|"Gated: D2+H6"| WebIQ
    end

    FIQ & WIQ & FabIQ & WebIQ --> Shield["Content Safety Prompt Shields<br/>(documents[] XPIA Screen + iq.citation.v1)"]
    Shield --> PyMath
```

## Risks and Mitigations

| Risk | Likelihood | Impact | Mitigation | Owner |
|---|---|---|---|---|
| `azure-search-documents==12.1.0` `KnowledgeBaseRetrievalClient` header binding differs from `2026-10-01` REST spec (`PL-09`, `EC-13`) | Medium | High | Verify `x-ms-query-source-authorization` support in `G0`/`G4` probes; fall back to direct signed `2026-10-01` REST client inside `FoundryIQAdapter` while keeping the pre-dispatch fail-closed guard active (`CP-2`). | Squad Implementor |
| Indirect prompt injection (XPIA) embedded in SEC filings, uploaded PDFs, or web/M365 snippets | Medium | High | Screen retrieved passages through Azure AI Content Safety Prompt Shields `documents` array before prompt assembly and block mutating MCP tools (`Council security G4`). | Security Planner & Squad Implementor |
| WorkIQ Copilot Credits quota exhaustion or missing tenant consent (`AADSTS65001`) disrupts advisor sessions | Medium | Low | Treat `isError: true`, `stoppedReason: "error"`, and consent errors as non-retryable for the turn and degrade cleanly to watermarked non-WorkIQ sources (`M365-EC-07`, `M365-EC-08`). | Squad Implementor |
| Deadline Lane (`2027-01-14`) `advisor` build runs before `P03-T04` sequential PII graph lands | High | High | Enforce `D11` / `COND-PRIV-02`: restrict `advisor` strictly to verified-synthetic `Conversation.mp3` with zero real client audio/PII until `G3` passes and DPO signs `DPIA-ACCEL-2026-001`. | Customer Compliance & Squad Deployer |

## Rollback / Exit Strategy

* **Per-Connector Feature Kill-Switches (`COND-RAI-10`):** Setting `IQ_FOUNDRY_ENABLED=false`, `IQ_WORK_ENABLED=false`, `IQ_FABRIC_ENABLED=false`, or `IQ_WEB_ENABLED=false` (drilled at `G6`) immediately disables the respective connector at runtime, routing requests to watermarked local fallbacks or deterministic abstention without container rebuilds.
* **External Boundary Lock:** Setting `ALLOW_EXTERNAL_DATA_BOUNDARY=false` globally severs all free-text external/cross-tenant IQ calls in a single configuration toggle.

## Affected Components

* `accelerator_common/iq/` (`gateway.py`, `foundry_iq.py`, `work_iq.py`, `fabric_iq.py`, `web_iq.py`, `citations.py`) and `accelerator_common/privacy/pii_pipeline.py`.
* `finagent_dynamic_app/backend/` (deterministic Piotroski/Altman Python modules + scenario-attributed prompts), `finagent_dynamic_app/m365/`, `deep_research_app/backend/` (`kb-deepresearch-protected` + 24h upload purge), and `advisor_productivity_app/backend/` (sequential `Speech -> PiiRedaction -> LLM` graph + affect-decoupled suitability check).
* `infra/bicep/accelerators/modules/search/main.bicep` and `modules/foundry/main.bicep` (`enableWebIq = false`).

## More Information

* **Periodic Review Trigger:** Revisit as customer gates `D1`–`D4`, `D12` (SME suitability matrix & evaluation interviews), `H-1`–`H-6`, and `DPIA-ACCEL-2026-001` are signed off prior to `P04`/`G4` production connector enablement.
* **Non-Authority Notice:** Deterministic Python suitability rules enforce customer-configured engineering constraints only; SEC/FINRA regulatory mapping and suitability determinations remain exclusively owned by Customer Legal and Compliance (`EC-37`).

> [!CAUTION]
> **Disclaimer:** This agent is an assistive tool only. It does not provide legal, regulatory, architectural, or compliance advice and does not replace architecture review boards, design authorities, technical leadership, legal counsel, or other qualified human reviewers. The output consists of suggested decisions, considered options, consequences, and lineage metadata to support a user's own architecture decision-making. All Architecture Decision Records, supersession lineage, ASR trigger evaluations, and handoff work items generated by this tool must be independently reviewed and validated by appropriate architecture and engineering reviewers before adoption. Outputs from this tool do not constitute architectural approval, design sign-off, or compliance certification.
