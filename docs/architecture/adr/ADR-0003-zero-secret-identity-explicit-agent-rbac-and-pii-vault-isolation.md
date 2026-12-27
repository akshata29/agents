---
id: "0003"
title: "Zero-Secret Workload Identities, Explicit Two-Phase Agent RBAC, Per-Secret Key Vault Scoping, and Isolated Cosmos PII Vault"
status: "accepted"
date: "2026-12-16"
proposed_date: "2026-12-16"
accepted_date: "2026-12-16"
deciders:
  - "Customer Security, Privacy, and Compliance Lead"
  - "Squad Council (System Architecture Reviewer, Security, Privacy, RAI, Cost Manager)"
  - "Squad Azure Architect"
consulted:
  - "Squad Researcher (OQ1 Identity Evidence)"
  - "Security Planner"
  - "Privacy Planner"
  - "Squad IaC Author"
informed:
  - "Squad Implementor"
  - "Squad Deployer"
affected_components:
  - "accelerator_common/identity"
  - "accelerator_common/persistence"
  - "accelerator_common/hitl"
  - "advisor_productivity_app/backend"
  - "deep_research_app/backend"
  - "infra/bicep/accelerators/modules/identity/main.bicep"
  - "infra/bicep/accelerators/modules/cosmos/main.bicep"
  - "infra/bicep/accelerators/modules/keyvault/main.bicep"
  - "infra/bicep/accelerators/modules/rbac/main.bicep"
  - ".github/workflows/deploy-bicep.yml"
effort: "L"
tags:
  - "asr-03"
  - "zero-secret"
  - "entra-agent-id"
  - "oq1"
  - "rbac"
  - "pii-vault"
  - "key-vault"
supersedes: null
superseded-by: null
related:
  - path: ".copilot-tracking/research/2026-12-16/oq1-identity-evidence.md"
    relation: "influenced-by"
    note: "Proves Foundry does not auto-assign downstream RBAC (OQ1b) and documents Python sidecar limits (OQ1a/c)."
  - path: "docs/architecture/2026-12-16-council-architecture-review.md"
    relation: "influenced-by"
    note: "Establishes Option T4a, Disposition R4, and Condition C-04 resolving the pii_token_vault principal paradox."
  - path: ".copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md"
    relation: "informational"
    note: "Implements 8 dedicated UAMIs, child-secret KV RBAC (COND-SEC-03), and dual Cosmos accounts in DL-13."
  - path: "docs/architecture/adr/ADR-0004-pluggable-iq-gateway-fail-closed-acls-and-data-boundaries.md"
    relation: "influences"
    note: "Supplies keyless FIC-backed OBO user assertions and uami-pii-vault isolation for sequential PII redaction."
asr_triggers:
  - kind: "security"
    evidence: ".copilot-tracking/research/2026-12-16/oq1-identity-evidence.md (OQ1b) and COND-SEC-03"
    note: "Eliminates static secrets, scopes KV RBAC per child secret, and grants explicit data-plane RBAC per principal."
  - kind: "compliance"
    evidence: "docs/architecture/2026-12-16-council-architecture-review.md (T4a, C-04) and COND-PRIV-03/04"
    note: "Physically and cryptographically separates raw PII tokens (cosmos-pii-vault) from pseudonymized state and audit."
  - kind: "maintainability"
    evidence: ".copilot-tracking/research/2026-12-16/oq1-identity-evidence.md (OQ1a, OQ1c, OQ1d)"
    note: "Avoids unverified ACA Auth SDK sidecars and E7/Agent 365 license coupling on the GA P01-P04 delivery path."
success_criteria:
  - metric: "Static secret and credential scan across repository and IaC"
    target: "0 static Azure keys, connection strings, or client secrets detected; local auth disabled on all PaaS resources"
    measurement_window: "Every PR and Gate G0/G1/G6 verification"
    source: "scripts/verify_secrets.ps1 and Bicep disableLocalAuth/allowSharedKeyAccess assertions"
  - metric: "PII token vault and Key Vault least-privilege RBAC isolation"
    target: "HTTP 403 Forbidden for all app, eval, M365, and Hosted Agent identities attempting cosmos-pii-vault or cross-secret reads"
    measurement_window: "Gate G1 Bicep review and Gate G3 negative RBAC integration test"
    source: "infra/bicep/accelerators/modules/cosmos/main.bicep and modules/keyvault/main.bicep"
  - metric: "Non-repudiable, PII-free human approval audit persistence"
    target: "100% of HITL decisions persist validated approver_oid, session/checkpoint IDs, SHA-256 digest, and OTel trace_id with 0 raw PII"
    measurement_window: "Gate G3 and Gate G5 audit verification"
    source: "CosmosApprovalAuditStore (accelerator_state.hitl_approval_audit)"
---

# ADR-0003: Zero-Secret Workload Identities, Explicit Two-Phase Agent RBAC, Per-Secret Key Vault Scoping, and Isolated Cosmos PII Vault

## Context

Legacy accelerator codebases stored static credentials (`AZURE_OPENAI_API_KEY`, `COSMOSDB_KEY`, `M365_CLIENT_SECRET`, `ENTRA_AGENT_CLIENT_SECRET`, `SPEECH_KEY`, `MCP_API_KEY`, Web PubSub connection strings; `C29`–`C31`), bypassed authentication when secrets were omitted, granted broad vault-level access, and lacked physical separation between pseudonymized workflow state and raw PII reversal tokens. In addition, upstream Microsoft Learn documentation appeared conflicted (`EC-35`) on whether Microsoft Foundry automatically assigns downstream RBAC to Hosted Agent Entra Agent IDs, and pre-critique designs created a principal paradox (`C-04`) by requiring `pii_token_vault` to be unreadable by application principals while running `pii_pipeline.py` inside application containers without a separate identity.

> "**No auto-assigned downstream RBAC.** Foundry creates the blueprint and identity automatically, but 'a newly created agent identity starts without resource permissions'. Grant Cosmos DB, AI Search, APIM and MCP access explicitly." — `.copilot-tracking/research/2026-12-16/oq1-identity-evidence.md` (`OQ1b` Bottom Line, `OQ1-EC-04`)
>
> "**C-04 (`G1` / `G3` — Resolve `pii_token_vault` UAMI & Per-DB RBAC Paradox):** Update Bicep (`P01-T04`) to provision either a separate Cosmos account (`cosmos-pii-{workload}-{env}-{reg}`) or database-scoped SQL role assignments (`/dbs/accelerator_state` for app/host UAMIs; `/dbs/pii_token_vault` exclusively for a dedicated `uami-pii-vault` secondary identity used only by `pii_pipeline.py`), never granting account-root `Cosmos DB Built-in Data Contributor` to app or hosted-agent principals." — `docs/architecture/2026-12-16-council-architecture-review.md` (`C-04`)
>
> "**Per-Secret Key Vault RBAC (`COND-SEC-03`)** ... `modules/keyvault/main.bicep` deploys RBAC-only Key Vault (`enableRbacAuthorization: true`, `enablePurgeProtection: true`), idempotent `@onlyIfNotExists()` disabled placeholder secrets (`fmp-api-key`, `tavily-api-key`, `pii-hmac-salt`), and **child-secret-scoped** `Key Vault Secrets User` grants (`fmp-api-key` -> `uami-finagent`, `tavily-api-key` -> `uami-deepresearch`, `pii-hmac-salt` -> `uami-pii-vault`)." — `.copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md` (§1)

## Decision Drivers

* **D-01 — Zero-Secret Mandate Across Runtime & CI/CD (`FR-001`, `CTX-03`):** Eliminate every Azure static key, client secret, and connection string across app runtimes, M365 Bot SSO/OBO, and GitHub Actions deployments (`docs/architecture/2026-12-16-council-architecture-review.md`, `CTX-03`).
* **D-02 — Deterministic Least-Privilege RBAC Under `OQ1` Platform Reality (`EC-35`, `OQ1b`):** Account for the verified fact that Foundry Hosted Agent `ServiceIdentity` principals receive zero automatic downstream permissions and are created only at agent-provisioning time (`.copilot-tracking/research/2026-12-16/oq1-identity-evidence.md`, Implications).
* **D-03 — Cryptographic Blast-Radius Isolation for Raw PII & Fallback Secrets (`COND-PRIV-03`, `COND-SEC-03`):** Prevent general application, evaluation, M365, or Hosted Agent principals from reading either raw PII pseudonymization mappings or another workload's third-party fallback secret (`docs/architecture/2026-12-16-council-architecture-review.md`, `T4a`, `C-04`).
* **D-04 — Non-Repudiable, PII-Free FinServ Approval & Telemetry Audit (`D14`, `D16`, `COND-PRIV-04`):** Bind human plan/recommendation approvals to cryptographically verified Entra `approver_oid` + `AgentSession` + SHA-256 digests + OTel `trace_id`/`span_id` without storing raw PII (`telemetry-foundations` PII-by-denylist).

## Considered Options

* **Option 1 (Chosen — 8 Dedicated UAMIs + Two-Phase `hostedAgentPrincipalIds` RBAC + Child-Secret KV RBAC + Dual-Account `cosmos-pii-vault` Isolation):** Provision 8 workload UAMIs (including isolated `uami-pii-vault`), FIC-backed keyless OBO + GitHub OIDC, explicit two-phase `hostedAgentPrincipalIds` data-plane RBAC, child-secret-scoped Key Vault RBAC, and two physically separate Cosmos DB accounts (`cosmos-accel-state-*` and `cosmos-pii-vault-*` restricted exclusively to `uami-pii-vault`), plus PII-free `hitl_approval_audit`.
* **Option 2 (`T4b` — Shared Single Cosmos Account, Vault-Scoped Key Vault RBAC & Assumed Platform Auto-RBAC):** Co-locate `accelerator_state` and `pii_token_vault` in one Cosmos account with account-level `Data Contributor`, assign `Key Vault Secrets User` at vault scope, and rely on Foundry to wire Hosted Agent permissions.
* **Option 3 (Mandatory Entra Auth SDK Sidecar Across All Self-Hosted ACA Containers at `P01`):** Provision Graph v1.0 `agentIdentityBlueprint` / `agentIdentity` objects and inject the localhost Entra Auth SDK companion container into every ACA app as the baseline identity plane.

## Decision Outcome

Chosen option: **Option 1 (8 Dedicated UAMIs + Two-Phase `hostedAgentPrincipalIds` RBAC + Child-Secret KV RBAC + Dual-Account `cosmos-pii-vault` Isolation)**, because it enforces strict physical and RBAC blast-radius isolation for PII tokens (`COND-PRIV-03`) and 3rd-party secrets (`COND-SEC-03`), resolves `OQ1b` with explicit per-data-plane RBAC, and keeps the GA `P01`–`P04` path free of unverified sidecar containers and E7/Agent 365 licensing gates (`OQ1a`, `OQ1d`).

| Decision Driver | Option 1: 8 UAMIs + Two-Phase RBAC + Dual Cosmos + Child KV RBAC | Option 2: Shared Cosmos + Vault KV + Auto-RBAC (`T4b`) | Option 3: Mandatory ACA Auth SDK Sidecar at `P01` |
|---|---|---|---|
| **D-01: Zero-Secret Mandate (`FR-001`)** | **Satisfied** — UAMI + FIC OBO + GitHub OIDC; `disableLocalAuth: true` across PaaS. | **Partial** — Keyless PaaS, but vault-wide KV access over-exposes 3rd-party fallback keys. | **Satisfied** — Uses blueprint FIC via localhost sidecar, plus Graph out-of-band setup. |
| **D-02: `OQ1` Explicit RBAC Reality** | **Satisfied** — Two-phase `hostedAgentPrincipalIds` grants Cosmos SQL, Search, Storage & JWT claims. | **Unsatisfied** — Fails at runtime because Foundry assigns zero downstream RBAC (`OQ1b`). | **Unsatisfied** — No Bicep resource type for blueprints; ACA Python sidecar lacks Learn verification (`OQ1a`/`c`). |
| **D-03: PII & Secret Blast-Radius Isolation** | **Satisfied** — Dedicated `cosmos-pii-vault-*` (`uami-pii-vault` only, 403 to apps) + child-secret KV RBAC. | **Unsatisfied** — Account-root Cosmos and vault-root KV roles expose PII tokens and peer secrets (`C-04`). | **Partial** — Agent IDs alone do not isolate co-hosted Cosmos DBs or vault-scoped secrets. |
| **D-04: Non-Repudiable PII-Free Audit** | **Satisfied** — JWKS-verified `approver_oid` + SHA-256 digests + OTel `trace_id` in no-TTL `hitl_approval_audit`. | **Unsatisfied** — Co-mingles audit and PII stores under shared app principals. | **Accepted-Tradeoff** — Adds per-agent directory objects, but Conditional Access requires E7/Agent 365 (`OQ1d`). |

### Consequences

* **Good**, because `modules/identity/main.bicep` provisions 8 least-privilege UAMIs (`uami-finagent`, `uami-finagent-mcp`, `uami-finagent-m365`, `uami-deepresearch`, `uami-advisor`, `uami-eval`, `uami-apim`, `uami-pii-vault`), all granted `Monitoring Metrics Publisher` on local-auth-disabled Application Insights (`DL-13`).
* **Good**, because `cosmos-pii-vault-*` (`pii_tokens` 24h TTL, per-session DEK crypto-shredding, one-way redaction of SSN/TIN/Card/Bank/DOB) grants SQL Data Contributor (`00000000-0000-0000-0000-000000000002`) **exclusively** to `uami-pii-vault`, returning `403` to every general app, eval, M365, and Hosted Agent principal (`COND-PRIV-03`).
* **Good**, because child-secret Key Vault RBAC ensures `uami-finagent` can read only `fmp-api-key`, `uami-deepresearch` only `tavily-api-key`, and `uami-pii-vault` only `pii-hmac-salt` (`COND-SEC-03`).
* **Bad**, because two Cosmos DB accounts increase baseline resource management and cost floor compared to a single shared account (mitigated via autoscale RU sizing and `Microsoft.Consumption/budgets` in `DL-13`), and containers running `pii_pipeline.py` must mount `uami-pii-vault` solely inside the isolated redaction client boundary.
* **Bad**, because Hosted Agent RBAC requires a **two-phase deployment** (`hostedAgentPrincipalIds = []` during initial infra deploy, followed by agent creation, `ServiceIdentity` object ID retrieval, and RBAC module re-apply; re-granting is also required on legacy-to-new identity migration per `OQ1-EC-04`).

### Confirmation

* **Static & IaC Verification (`G0`/`G1` — Verified in `DL-13`):** `az bicep build` and `pwsh -NoProfile -File scripts/verify_secrets.ps1 -Paths infra,scripts,.github` passed with **0 findings**; `.github/workflows/deploy-bicep.yml` uses keyless OIDC (`vars.AZURE_*` only, zero `secrets.*`).
* **Runtime Security & Privacy Gates (`G2`/`G3`):** Automated tests verify JWKS signature validation in `easy_auth.py` (`Return401` ACA `authConfigs`), negative `403` access checks against `cosmos-pii-vault-*` using app UAMIs, and 100% PII-free `AuditApprovalRecord` entries (`approver_oid` + SHA-256 digests + OTel `trace_id`).

## Pros and Cons of the Options

### Option 1: 8 Dedicated UAMIs + Two-Phase `hostedAgentPrincipalIds` RBAC + Child-Secret KV RBAC + Dual-Account `cosmos-pii-vault`

Combines per-workload UAMIs and FIC keyless OBO for ACA, two-phase explicit data-plane RBAC for Hosted Agent Entra Agent IDs, child-secret Key Vault RBAC, and physically separate `cosmos-accel-state-*` vs. `cosmos-pii-vault-*` accounts.

* **Good**, because each data plane uses its exact required authorization primitive (`OQ1b`): database-scoped Cosmos `sqlRoleAssignments`, AI Search `Search Index Data Reader`, Key Vault child-secret RBAC, and APIM/MCP JWT `<required-claims>`.
* **Good**, because `hitl_approval_audit` (`no TTL`, no delete, monthly storage-growth alert until `D14` WORM/CMK sign-off) stores only cryptographic hashes and `approver_oid`, keeping right-to-erasure / crypto-shredding confined to `cosmos-pii-vault-*` (`COND-PRIV-04`).
* **Neutral**, because self-hosted ACA Entra Agent ID via the Auth SDK sidecar remains preserved as an optional post-GA enhancement gated on lab verification (`OQ1` Implications).
* **Bad**, because `Squad Deployer` must execute a post-agent-creation RBAC pass whenever new Hosted Agents are registered in `P05-T03`.

### Option 2: Shared Single Cosmos Account, Vault-Scoped Key Vault RBAC & Assumed Platform Auto-RBAC (`T4b`)

Uses one Cosmos DB account with account-root `Data Contributor`, vault-level Key Vault RBAC, and no `hostedAgentPrincipalIds` parameter.

* **Good**, because counter-evidence shows fewer ARM resources, simpler single-pass Bicep deployment, and lower baseline Cosmos RU overhead.
* **Bad**, because `OQ1-EC-04` proves Hosted Agents start with zero downstream permissions (causing immediate runtime `403`s on Cosmos and Search).
* **Bad**, because any compromised tool or prompt-injected agent sharing an account-scoped UAMI could query `pii_token_vault` or read unrelated 3rd-party API keys (`PC-009`, `COND-PRIV-03`, `COND-SEC-03`).

### Option 3: Mandatory Entra Auth SDK Sidecar Across All Self-Hosted ACA Containers at `P01`

Deploys the Microsoft Entra Auth SDK companion container alongside every Python ACA app to issue Entra Agent ID tokens over loopback HTTP (`OQ1-EC-02`, `OQ1-EC-03`).

* **Good**, because every self-hosted agent receives a distinct `ServiceIdentity` principal in Entra ID rather than a workload UAMI (`OQ1-EC-06`).
* **Bad**, because `msal` and `azure-identity` lack native Python agent-identity APIs, ACA multi-container loopback behavior has no verified Learn tutorial (`OQ1a`/`OQ1c`), Bicep lacks blueprint resource types, and Conditional Access / Defender posture governance requires Microsoft 365 E7 or Agent 365 premium licensing (`OQ1d`).

## Architecture Diagram (Mermaid)

```mermaid
flowchart TB
    subgraph Identities["Entra ID Keyless Principals (Zero Client Secrets)"]
        AppUAMIs["7 Workload UAMIs<br/>(finagent, mcp, m365, deepresearch, advisor, eval, apim)<br/>+ FIC for EasyAuth & Bot WORKIQ_SSO OBO"]
        PiiUAMI["8th Isolated UAMI: uami-pii-vault<br/>(Bound ONLY to pii_pipeline client)"]
        AgentIDs["Hosted Agent Entra Agent IDs<br/>(ServiceIdentity Object IDs -> hostedAgentPrincipalIds)"]
    end

    subgraph DataPlanes["Least-Privilege Scoped Data Planes (snet-pe 10.20.4.0/24)"]
        KV["Key Vault (RBAC + Purge Protection)<br/>Child-Secret Scoped:<br/>fmp-api-key | tavily-api-key | pii-hmac-salt"]
        StateCosmos["cosmos-accel-state-* (DB: accelerator_state)<br/>Pseudonymized Sessions | /workflow_run_id Checkpoints<br/>hitl_approval_audit (No TTL, PII-Free SHA-256 + approver_oid)"]
        PiiCosmos["cosmos-pii-vault-* (DB: pii_token_vault)<br/>pii_tokens (24h TTL, Per-Session DEK)<br/>403 Forbidden to All App & Agent Principals"]
    end

    AppUAMIs -->|"DB-Scoped SQL Role"| StateCosmos
    AgentIDs -.->|"Two-Phase Explicit SQL & Search RBAC"| StateCosmos
    PiiUAMI ==>|"Exclusive SQL Data Contributor"| PiiCosmos
    AppUAMIs -.->|"finagent->fmp | deepresearch->tavily"| KV
    PiiUAMI -.->|"pii-hmac-salt only"| KV
```

## Risks and Mitigations

| Risk | Likelihood | Impact | Mitigation | Owner |
|---|---|---|---|---|
| ARM `principalType: ServicePrincipal` propagation delay or type mismatch for `ServiceIdentity` (`OQ1`) | Medium | Medium | Execute two-phase RBAC deployment after agent creation and verify in sandbox (`CP-4`) before flipping `FEATURE_HOSTED_AGENTS=true` in `P05-T03`. | Squad Deployer & Squad Researcher |
| Co-resident container code accidentally accesses `uami-pii-vault` credentials | Low | High | Bind `uami-pii-vault` explicit `client_id` solely inside `pii_pipeline.py`, enforce one-way redaction for high-risk identifiers (SSN/TIN/Card/Bank/DOB), and prohibit `uami-pii-vault` on `finagent`, `m365`, `mcp`, and `eval` containers (`COND-PRIV-03`). | Squad Implementor & Security Planner |
| Unbounded growth of no-TTL `hitl_approval_audit` container prior to `D14` WORM archival sign-off | Medium | Low | Store compact PII-free SHA-256 records only and configure a monthly Cosmos storage-growth alert (`DL-01` §6 `D14`). | Squad Cost Manager & Squad IaC Author |
| Raw header spoofing on `x-ms-client-principal-id` or `sample_user` fallback (`C31`) | Low | High | Enforce Container Apps `authConfigs` `Return401`, cryptographic JWKS JWT validation in `easy_auth.py`, and hard-block `sample_user` outside `local` (`COND-SEC-04`). | Squad Implementor |

## Rollback / Exit Strategy

* **Hosted Agent Identity Rollback:** Passing `hostedAgentPrincipalIds = []` to `infra/bicep/accelerators/main.bicep` cleanly omits Hosted Agent role assignments while preserving all 8 UAMI workload grants.
* **Key Vault Fallback Key Revocation:** Disabling `fmp-api-key` or `tavily-api-key` versions in Key Vault revokes 3rd-party egress credentials immediately without rotating workload identities or redeploying Bicep.
* **Crypto-Shredding Exit:** Expiring or deleting per-session DEKs / 24h TTL items in `cosmos-pii-vault-*` renders pseudonym tokens irreversible without mutating immutable `hitl_approval_audit` records (`COND-PRIV-03`, `COND-PRIV-04`).

## Affected Components

* `infra/bicep/accelerators/modules/{identity,cosmos,keyvault,rbac,containerapps}/main.bicep`, `.github/workflows/deploy-bicep.yml`, and `scripts/Setup-AzureOidc.ps1`.
* `accelerator_common/identity/` (`credential.py`, `easy_auth.py`), `accelerator_common/persistence/`, `accelerator_common/hitl/` (`CosmosApprovalAuditStore`), and `accelerator_common/privacy/` (`pii_pipeline.py`).
* `finagent_dynamic_app/m365/host/`, `advisor_productivity_app/backend/`, and `deep_research_app/backend/`.

## More Information

* **Periodic Review Trigger:** Revisit once `D14` (SEC Rule 17a-4 / FINRA 4511 CMK & WORM retention schedule) and `D16` (`backend_validated_jwt` vs. time-bounded `host_attested` waiver) are formally recorded by Customer Compliance, and after `OQ1` sandbox testing completes in `P05-T03`.
* **Upstream Evidence:** `.copilot-tracking/research/2026-12-16/oq1-identity-evidence.md`, `docs/architecture/2026-12-16-council-architecture-review.md` (`ASR-03`, `T4a`, `R4`, `C-04`), and `.copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md` (`DL-13`).

> [!CAUTION]
> **Disclaimer:** This agent is an assistive tool only. It does not provide legal, regulatory, architectural, or compliance advice and does not replace architecture review boards, design authorities, technical leadership, legal counsel, or other qualified human reviewers. The output consists of suggested decisions, considered options, consequences, and lineage metadata to support a user's own architecture decision-making. All Architecture Decision Records, supersession lineage, ASR trigger evaluations, and handoff work items generated by this tool must be independently reviewed and validated by appropriate architecture and engineering reviewers before adoption. Outputs from this tool do not constitute architectural approval, design sign-off, or compliance certification.
