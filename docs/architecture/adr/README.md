# Architecture Decision Records (`docs/architecture/adr/`)

Canonical MADR v4.0.0 Architecture Decision Record (ADR) catalog for the multi-accelerator Microsoft Agent Framework (MAF) 1.28 GA, Microsoft IQ Layer (`FoundryIQ`, `WebIQ`, `WorkIQ`, `FabricIQ`), APIM AI Gateway, and Microsoft Foundry v2 modernization (`finagent_dynamic_app` + `m365`, `deep_research_app`, `advisor_productivity_app`, `patterns/`, `accelerator_common/`, and `infra/bicep/accelerators/`).

* **Standard & Format:** MADR v4.0.0 (CC0-1.0) with HVE frontmatter overlay (`id`, `status`, `proposed_date`, `accepted_date`, `deciders`, `affected_components`, `asr_triggers`, `success_criteria`, `supersedes`, `superseded-by`, `related`) and Mermaid architecture diagrams.
* **Directory Canonicalization (`C-07`):** Standardizes on `docs/architecture/adr/` per `P01-T05` (`DL-14`), reconciling earlier references in `docs/architecture/2026-12-16-council-architecture-review.md` and `docs/architecture/accelerator-foundry-iq-target-hld-lld.md` (§8.2).
* **Squad Run Provenance:** Run `<environment-id>` (`from-planner-handoff` batch authoring from ratified Squad Council, Caldova live inventory, `OQ1` Entra Agent ID research, and `DL-13` Bicep IaC evidence).

---

## ADR Index (`ADR-0001` – `ADR-0005`)

| ADR ID | ASR Ref | ADR File & Title | Status | Accepted Date | ASR Triggers | Key Governing Decisions, Seams & Conditions |
|---|---|---|---|---|---|---|
| **ADR-0001** | `ASR-01` | [ADR-0001-hybrid-aca-and-opt-in-foundry-hosted-agents.md](ADR-0001-hybrid-aca-and-opt-in-foundry-hosted-agents.md) — *Hybrid Azure Container Apps Runtime Shells with M365 Path A Baseline and Opt-In Foundry Hosted Agents* | `accepted` | `2026-12-16` | `availability`, `security`, `maintainability`, `evolvability` | `T5a`, `R5`, `R8`, `D1`, `D6`, `D8`, `D16`, `C-02` (`[m365]` extra isolation), `C-06` (async checkpoints & FIC JWT forwarding), `EC-33`, `EC-34` (`responses`-only pilot on `:8088`), `M365-EC-06` |
| **ADR-0002** | `ASR-02` | [ADR-0002-governed-apim-ai-gateway-stateless-vs-stateful-routing.md](ADR-0002-governed-apim-ai-gateway-stateless-vs-stateful-routing.md) — *Governed APIM AI Gateway Separating Stateless Inference Pools from Sticky Stateful Project and MCP Planes* | `accepted` | `2026-12-16` | `availability`, `security`, `cost`, `performance`, `maintainability` | `T3a`, `R3`, `C-03`, `D15` (`StandardV2` `dev`/`prod` default), `S-02` (JWT `appid` + 6-value `MODEL_*` allowlist), `S-13` (default-OFF cache + JWT `tid`/`oid` `<vary-by>`), `S-25` (`store=false` stateless pool vs. sticky `/api/projects/*` + SSE `buffer-response="false"`), `COND-RAI-08` |
| **ADR-0003** | `ASR-03` | [ADR-0003-zero-secret-identity-explicit-agent-rbac-and-pii-vault-isolation.md](ADR-0003-zero-secret-identity-explicit-agent-rbac-and-pii-vault-isolation.md) — *Zero-Secret Workload Identities, Explicit Two-Phase Agent RBAC, Per-Secret Key Vault Scoping, and Isolated Cosmos PII Vault* | `accepted` | `2026-12-16` | `security`, `compliance`, `maintainability` | `T4a`, `R4`, `C-04`, `OQ1` (`OQ1a`–`OQ1d`, `EC-35` zero auto-RBAC -> two-phase `hostedAgentPrincipalIds`), 8 dedicated UAMIs, `COND-SEC-03` (child-secret KV RBAC), `COND-PRIV-03`/`04` (`cosmos-pii-vault-*` + `uami-pii-vault` 403 isolation + PII-free no-TTL `hitl_approval_audit`), `D14` |
| **ADR-0004** | `ASR-04` | [ADR-0004-pluggable-iq-gateway-fail-closed-acls-and-data-boundaries.md](ADR-0004-pluggable-iq-gateway-fail-closed-acls-and-data-boundaries.md) — *Pluggable IQ Gateway with Fail-Closed Query ACLs, Explicit Data Boundaries, and Deterministic Financial/Suitability Separation* | `accepted` | `2026-12-16` | `security`, `compliance`, `availability`, `maintainability` | `R7`, `C-05`, `D1`–`D4`, `D10` (`ALLOW_EXTERNAL_DATA_BOUNDARY=false`), `EC-14` (fail-closed `x-ms-query-source-authorization` + `session_id` OData filter), `WorkIQ.Read` interactive OBO allowlist, `COND-PRIV-01`/`02`/`05`/`06` (sequential `Speech -> PiiRedaction -> LLM`), `COND-RAI-01`/`02`/`04`/`05` (Python Piotroski/Altman math & affect-decoupled suitability) |
| **ADR-0005** | `ASR-05` | [ADR-0005-caldova-policy-aligned-eastus2-westcentralus-region-pairing.md](ADR-0005-caldova-policy-aligned-eastus2-westcentralus-region-pairing.md) — *Caldova Policy-Aligned eastus2 and westcentralus Region Pairing, Non-Dedicated Search Sizing, and Non-Colliding Spoke CIDR* | `accepted` | `2026-12-16` | `compliance`, `availability`, `cost`, `scalability` | `DL-01`, `D5` (`0` PTU, 5 `GlobalStandard` GA GPT-5.4/5.6 deployments), supersedes pre-discovery `eastus`/`westus3` due to `sredemo-foundation` `allowed-locations` `Deny` (`eastus2` + `westcentralus`) & mandatory tags (`owner`, `tier`, `service`), `Basic`/`S1` non-Dedicated Search (`ARCH-04`), `10.20.0.0/16` spoke CIDR avoiding `192.168.0.0/24` (`L3-W49`), Consumption budgets |

---

## Upstream Evidence & Governance Traceability

* **Squad Council Architecture Review:** [`docs/architecture/2026-12-16-council-architecture-review.md`](../2026-12-16-council-architecture-review.md)
* **Caldova Subscription Governance & `G0` Decision Ledger (`DL-01`):** [`docs/architecture/model-deployment-inventory.md`](../model-deployment-inventory.md)
* **Target Azure & Foundry v2 HLD/LLD:** [`docs/architecture/accelerator-foundry-iq-target-hld-lld.md`](../accelerator-foundry-iq-target-hld-lld.md)
* **M365 Channel & Delegated WorkIQ Readiness Blueprint:** [`docs/architecture/m365-workiq-channel-readiness.md`](../m365-workiq-channel-readiness.md)
* **OQ1 Entra Agent ID Research Note (`DL-02`):** [`.copilot-tracking/research/2026-12-16/oq1-identity-evidence.md`](../../../.copilot-tracking/research/2026-12-16/oq1-identity-evidence.md)
* **P01 Bicep IaC & APIM Policy Change Record (`DL-13`):** [`.copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md`](../../../.copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md)

## Lifecycle & Supersession Conventions

1. **Immutability:** Accepted ADRs are immutable historical and architectural records. Substantive changes to an accepted decision require authoring a new ADR (`ADR-NNNN-...`) that sets `supersedes: "{prior-NNNN}"` and atomically updates the prior ADR's `status: "superseded"` and `superseded-by: "{new-NNNN}"`.
2. **Personas, Not People:** Stakeholder roles (`deciders`, `consulted`, `informed`) are recorded by functional role or team persona rather than personal contact details, email addresses, or credentials.
3. **Validation Gate:** Every ADR in this directory is validated against `validate_frontmatter.py` (MADR v4 + HVE schema, required body sections, citations, and driver comparison matrix) and `scan_sensitive_content.py` (zero high-confidence PII, internal URL, or credential findings).

> [!CAUTION]
> **Disclaimer:** This agent is an assistive tool only. It does not provide legal, regulatory, architectural, or compliance advice and does not replace architecture review boards, design authorities, technical leadership, legal counsel, or other qualified human reviewers. The output consists of suggested decisions, considered options, consequences, and lineage metadata to support a user's own architecture decision-making. All Architecture Decision Records, supersession lineage, ASR trigger evaluations, and handoff work items generated by this tool must be independently reviewed and validated by appropriate architecture and engineering reviewers before adoption. Outputs from this tool do not constitute architectural approval, design sign-off, or compliance certification.
