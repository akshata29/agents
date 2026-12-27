---
id: "0005"
title: "Caldova Policy-Aligned eastus2 and westcentralus Region Pairing, Non-Dedicated Search Sizing, and Non-Colliding Spoke CIDR"
status: "accepted"
date: "2026-12-16"
proposed_date: "2026-12-16"
accepted_date: "2026-12-16"
deciders:
  - "Customer Cloud Platform and Engineering Lead"
  - "Squad Council (System Architecture Reviewer, Security, Privacy, RAI, Cost Manager)"
  - "Squad Azure Architect"
consulted:
  - "Squad IaC Author"
  - "Squad Cost Manager"
  - "Squad Deployer"
informed:
  - "Squad Implementor"
affected_components:
  - "infra/bicep/accelerators/types.bicep"
  - "infra/bicep/accelerators/main.bicep"
  - "infra/bicep/accelerators/main.dev.bicepparam"
  - "infra/bicep/accelerators/main.stg.bicepparam"
  - "infra/bicep/accelerators/main.prod.bicepparam"
  - "infra/bicep/accelerators/modules/network/main.bicep"
  - "infra/bicep/accelerators/modules/search/main.bicep"
  - "infra/bicep/accelerators/modules/foundry/main.bicep"
  - "infra/bicep/accelerators/modules/budget/main.bicep"
effort: "M"
tags:
  - "asr-05"
  - "azure-policy"
  - "caldova"
  - "eastus2"
  - "westcentralus"
  - "ai-search"
  - "networking"
  - "d5"
supersedes: null
superseded-by: null
related:
  - path: "docs/architecture/model-deployment-inventory.md"
    relation: "influenced-by"
    note: "Live Caldova CLI audit establishing allowed-locations Deny policy, mandatory tags, and D5 GPT-5.x inventory."
  - path: "docs/architecture/accelerator-foundry-iq-target-hld-lld.md"
    relation: "influences"
    note: "Supersedes pre-discovery eastus/westus3 regional baseline (Section 5.1, Section 6, ASR-05) via DL-01 errata."
  - path: ".copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md"
    relation: "informational"
    note: "Verifies AllowedAzureLocation, MandatoryResourceTags, S1/Basic Search, and 10.20.0.0/16 CIDR in Bicep."
  - path: "docs/architecture/adr/ADR-0002-governed-apim-ai-gateway-stateless-vs-stateful-routing.md"
    relation: "influences"
    note: "Supplies primary eastus2 and secondary westcentralus endpoints for APIM foundry-inference-pool."
asr_triggers:
  - kind: "compliance"
    evidence: "docs/architecture/model-deployment-inventory.md (Section 1.2, sredemo-foundation Deny policies)"
    note: "ARM deployments fail hard unless constrained to eastus2/westcentralus (+global) with owner, tier, service tags."
  - kind: "availability"
    evidence: "docs/architecture/model-deployment-inventory.md (Section 1.2, Section 4) and ARCH-03 (L3-W49)"
    note: "Pairs eastus2 with westcentralus failover, avoids Dedicated Search blocks, and forbids 192.168.0.0/24 collisions."
  - kind: "cost"
    evidence: ".copilot-tracking/changes/2026-12-16-p01-bicep-iac-changes.md (Section 1, modules/budget/main.bicep)"
    note: "Uses Basic Search in dev, S1 (2-replica) in prod, 0 PTU GlobalStandard models, and native Consumption budgets."
  - kind: "scalability"
    evidence: "docs/architecture/model-deployment-inventory.md (Section 3, Section 4, D5)"
    note: "Isolates dedicated aif-accel-*-eus2 GlobalStandard GPT-5.4/5.6 quota from sister Caldova workloads."
success_criteria:
  - metric: "Bicep template and multi-environment parameter compilation under policy constraints"
    target: "az bicep build and build-params (dev, stg, prod) exit 0 with AllowedAzureLocation = eastus2 | westcentralus"
    measurement_window: "Every CI run and Gate G1 static verification"
    source: "infra/bicep/accelerators/types.bicep and main.{dev,stg,prod}.bicepparam"
  - metric: "Subscription Azure Policy compliance on gated deployment preview"
    target: "0 PolicyViolation errors from allowed-locations or require-tag-{owner,tier,service} during az deployment sub what-if"
    measurement_window: "Gate G1 / P01-T06 Squad Deployer dry-run"
    source: "Caldova subscription <environment-id> policy evaluation"
  - metric: "Search SKU and Spoke VNet CIDR safety compliance"
    target: "0 standard3/HighDensity/Dedicated Search SKUs in eastus2 and 0 subnets overlapping 192.168.0.0/24"
    measurement_window: "Gate G1 Bicep review and continuous IaC validation"
    source: "infra/bicep/accelerators/modules/search/main.bicep and modules/network/main.bicep"
---

# ADR-0005: Caldova Policy-Aligned eastus2 and westcentralus Region Pairing, Non-Dedicated Search Sizing, and Non-Colliding Spoke CIDR

## Context

Pre-discovery architecture planning (`docs/architecture/accelerator-foundry-iq-target-hld-lld.md` §5.1, §6, §8.1 `ASR-05`) originally proposed `eastus` (`eus`) Primary + `westus3` (`wus3`) Secondary to steer clear of `eastus2` Dedicated AI Search capacity blocks (`ARCH-04`) and `northcentralus`/`southcentralus`/`westus` Function-tool gaps (`ARCH-02`). On `2026-12-16`, live Azure CLI discovery (`docs/architecture/model-deployment-inventory.md`, `DL-01`) against the target subscription `ME-contoso-operator-1` (`<environment-id>`) uncovered active `sredemo-foundation` / `sredemo-contoso-foundation` Azure Policy `Deny` guardrails that prohibit `eastus`, `westus3`, and `uksouth` outright—permitting **only `eastus2` and `westcentralus`** (plus `global`) and requiring mandatory `owner`, `tier`, and `service` tags on every resource group and taggable resource. This ADR formally **supersedes the pre-discovery `eastus`/`westus3` HLD regional specification** while preserving all Foundry v2, Search, and VNet safety invariants.

> "Live Azure CLI discovery executed on **`2026-12-16`** against the target subscription established mandatory platform guardrails (`Deny` effect) that supersede the pre-discovery regional assumptions (`eastus` / `westus3`) in `docs/architecture/accelerator-foundry-iq-target-hld-lld.md`... **`allowed-locations` | `Deny` | ONLY `eastus2` and `westcentralus` are permitted** for regional ARM resources (`global` remains permitted for Private DNS zones, RBAC role assignments, and global control-plane resources)." — `docs/architecture/model-deployment-inventory.md` (§1, §1.2)
>
> "To respect regional dedicated-cluster constraints in `eastus2` and satisfy the Council `cost-manager` SKU condition, **do NOT request `S3 High Density` or Dedicated capacity tiers in `eastus2`**; provision **`Basic` SKU in `dev`** (`srch-accel-dev-eus2`) and **`Standard S1` (2 replicas for ZRS SLA) in `prod`**." — `docs/architecture/model-deployment-inventory.md` (§1.2)
>
> "**Forbidden CIDR Warning (`L3-W49`):** Never place Private Endpoints in **`192.168.0.0/24`** — it overlaps the internal Hosted Agent VM sandbox network and causes `EHOSTUNREACH` even when Private DNS resolves." — `docs/architecture/accelerator-foundry-iq-target-hld-lld.md` (§5.2, `ARCH-03`)

## Decision Drivers

* **D-01 — Hard Azure Policy `Deny` Compliance Ahead of `2027-01-14` (`DL-01` §1.2, `CTX-02`):** Infrastructure must deploy cleanly into Caldova without blocking on management-group policy exemption workflows ahead of the 29-day `gpt-4o (2024-05-13)` retirement deadline.
* **D-02 — Full Foundry v2, Function Tool, GPT-5.x & Search Feature Parity (`D5`, `ARCH-02`, `ARCH-04`):** Primary and secondary regions must support Foundry Project v2, Responses API, Function + MCP tools, `GlobalStandard` GPT-5.4/5.6/Model Router deployments, and Foundry IQ (`2026-10-01` GA) without triggering `eastus2` Dedicated Search cluster blocks.
* **D-03 — Same-Region VNet Co-Location & Sandbox CIDR Non-Collision (`ARCH-03`, `L3-W49`):** Foundry `AIServices` and its delegated `snet-foundry-agents` subnet must reside in the same region and subscription, and spoke addressing must avoid `192.168.0.0/24`.
* **D-04 — Workload Quota Isolation & FinOps Governance (`DL-01` §3, Council `cost-manager`):** Prevent noisy-neighbor TPM contention or RBAC overlap with pre-existing sister RGs (`rg-agent365-complexagent`, `rg-voicecrm-demo-eus2`, `rg-waypoint-agents-sxcrcvkp`) while enforcing hard monthly budget alerts.

## Considered Options

* **Option 1 (Chosen — `eastus2` Primary + `westcentralus` Secondary + `Basic`/`S1` Non-Dedicated Search + `10.20.0.0/16` Spoke CIDR + Mandatory Foundation Tags):** Standardize on `eastus2` (`eus2`, `rg-ai-accel-{env}-eus2`) as Primary and `westcentralus` (`wcus`) as Secondary failover (`stg`/`prod`); enforce `@sealed()` `AllowedAzureLocation` and `MandatoryResourceTags`; deploy dedicated `aif-accel-{env}-eus2` with 5 deduplicated `GlobalStandard` GA deployments (`0` PTU); cap AI Search at `basic` (`dev`) and `standard` `S1` 2-replica (`stg`/`prod`, never `S3 High Density` or Dedicated); and constrain `vnet-accel-{env}-eus2` to `10.20.0.0/16` (forbidding `192.168.0.0/24`).
* **Option 2 (Retain Pre-Discovery `eastus` + `westus3` and Seek Management-Group Policy Exemption):** Keep the initial HLD `eastus`/`westus3` parameters and request an organizational policy exception to `sredemo-foundation` `allowed-locations`.
* **Option 3 (Split Primary Services Across Regions or Share Existing `eastus2` Foundry Accounts):** Place Foundry in `eastus2` while moving primary AI Search to `westcentralus` (or reuse an approved existing Foundry account in `eastus2`).

## Decision Outcome

Chosen option: **Option 1 (`eastus2` Primary + `westcentralus` Secondary + `Basic`/`S1` Non-Dedicated Search + `10.20.0.0/16` Spoke CIDR + Mandatory Foundation Tags)**, because it satisfies every active `sredemo-foundation` `Deny` policy immediately, avoids `eastus2`'s Dedicated/`S3 High Density` Search restriction by right-sizing on verified `basic`/`S1` SKUs, prevents `192.168.0.0/24` sandbox routing blackholes, and isolates dedicated GPT-5.4/5.6 `GlobalStandard` quota.

| Decision Driver | Option 1: `eastus2` + `westcentralus` + `Basic`/`S1` Search + `10.20.0.0/16` | Option 2: `eastus` + `westus3` via Policy Exemption | Option 3: Cross-Region Primary Search or Shared Sister Foundry |
|---|---|---|---|
| **D-01: Caldova `Deny` Policy Compliance** | **Satisfied** — `@sealed()` types enforce `eastus2`/`westcentralus` and `owner`/`tier`/`service` tags (`DL-13`). | **Unsatisfied** — Blocked immediately by `allowed-locations` `Deny` policy, jeopardizing `2027-01-14`. | **Partial** — Policy-compliant if limited to `eastus2`/`westcentralus` (sister `uksouth` RG is blocked). |
| **D-02: Foundry v2, GPT-5.x & Search Parity** | **Satisfied** — Live-verified `eastus2` GPT-5.x quota + Function tools + `basic`/`S1` Search (`2026-10-01` GA). | **Satisfied** — Full parity in `eastus`/`westus3`, but undeployable under tenant governance. | **Accepted-Tradeoff** — Adds cross-region retrieval latency and egress on every FoundryIQ query. |
| **D-03: VNet Co-Location & CIDR Guard** | **Satisfied** — Co-locates `aif-accel-*-eus2` and `vnet-accel-*-eus2` (`10.20.0.0/16`, zero `192.168.0.0/24`). | **Unsatisfied** — Cannot deploy VNet in `eastus` under `allowed-locations` `Deny`. | **Unsatisfied** — Sharing sister Foundry accounts blocks dedicated `snet-foundry-agents` VNet injection. |
| **D-04: Quota Isolation & FinOps Caps** | **Satisfied** — Dedicated `aif-accel-*-eus2` (`0` PTU) + `$1,500`/`$2,750`/`$5,000` `Microsoft.Consumption/budgets`. | **Neutral** — Same SKU profile if policy exemption were granted. | **Unsatisfied** — Noisy-neighbor TPM contention and RBAC blast-radius overlap with `agent365`/`voicecrm`. |

### Consequences

* **Good**, because `infra/bicep/accelerators/types.bicep` encodes `AllowedAzureLocation = 'eastus2' | 'westcentralus'` and `@sealed() type MandatoryResourceTags` (`owner`, `tier`, `service: 'ai-accelerators'`) at compile time, preventing policy-violating PRs from merging (`DL-13`).
* **Good**, because `aif-accel-{env}-eus2` provisions 5 serialized (`@batchSize(1)`) `GlobalStandard` GA deployments (`gpt-5.4` `2026-03-05` shared by `MODEL_PLANNER`/`MODEL_SPECIALIST`, `gpt-5.6-sol` `2026-07-09` for `MODEL_SYNTHESIZER`, `gpt-5.4-mini` `2026-03-17` for `MODEL_FAST`, `model-router` `2025-11-18` for `MODEL_ROUTER`, and `text-embedding-3-large` `1` for `MODEL_EMBEDDING`) with **zero PTU migration exposure** (`D5`, `EC-30`).
* **Good**, because restricting AI Search to `basic` (`dev`) and `standard` `S1` (`replicaCount: 2` in `stg`/`prod`) with Confidential Computing OFF avoids both `eastus2`'s Dedicated/`S3 High Density` capacity block (`ARCH-04`) and runaway Search spend, reinforced by RG-scoped `Microsoft.Consumption/budgets` (`70%`/`90%`/`100%` actual + `100%` forecast alerts).
* **Bad**, because workloads that eventually grow beyond `Standard S1`/`S2` scale limits into Dedicated or `S3 High Density` Search clusters cannot scale vertically inside `eastus2` and would need to place that Search index in `westcentralus` (`ARCH-04`).
* **Neutral**, because `docs/architecture/accelerator-foundry-iq-target-hld-lld.md` retains its original `eastus`/`westus3` pre-discovery text until its scheduled post-`G1` errata pass, with `docs/architecture/model-deployment-inventory.md` §7 and this ADR serving as the authoritative regional record.

### Confirmation

* **Static Bicep Compilation (`G1` — Verified in `DL-13`):** `az bicep build` and `az bicep build-params` across `main.{dev,stg,prod}.bicepparam` exited `0` with `0` errors and `0` warnings against Bicep CLI `0.48.1`.
* **Subscription Dry-Run (`P01-T06`):** `Squad Deployer` runs `az deployment sub what-if --location eastus2 --template-file infra/bicep/accelerators/main.bicep --parameters infra/bicep/accelerators/main.dev.bicepparam` behind the Impactful-Action Gate to verify zero `sredemo-foundation` policy denials before provisioning `rg-ai-accel-dev-eus2`.

## Pros and Cons of the Options

### Option 1: `eastus2` Primary + `westcentralus` Secondary + `Basic`/`S1` Search + `10.20.0.0/16` Spoke CIDR

Aligns primary (`eastus2`) and secondary (`westcentralus`) placement directly to Caldova's `allowed-locations` policy, right-sizes Search on non-Dedicated SKUs, enforces mandatory tags, and locks spoke subnets inside `10.20.0.0/16`.

* **Good**, because all 5 spoke subnets (`snet-aca` `10.20.0.0/23`, `snet-apim` `10.20.2.0/26`, `snet-foundry-agents` `10.20.3.0/24`, `snet-pe` `10.20.4.0/24`, `snet-cicd-runners` `10.20.5.0/27`) stay disjoint from `192.168.0.0/24` (`L3-W49`) and Hub `10.10.0.0/16`.
* **Good**, because `westcentralus` provides policy-permitted secondary model failover (`aif-accel-{env}-wcus`) and Cosmos DB secondary read/backup in `stg`/`prod` while avoiding `northcentralus`/`southcentralus`/`westus` Function-tool gaps (`ARCH-02`).
* **Neutral**, because global ARM resources (Private DNS zones, RBAC assignments, `Microsoft.Consumption/budgets`, and gated `Microsoft.WebIQ/accounts`) remain permitted under `allowed-locations` (`location: 'global'`).
* **Bad**, because preview `Microsoft Retriever 1` (noted in `westus3` per `ARCH-04`) is unavailable if restricted to `westus3`, keeping `FoundryIQ` on GA `knowledgeRetrieval: 'standard'` (`2026-10-01`).

### Option 2: Retain Pre-Discovery `eastus` + `westus3` and Seek Policy Exemption

Preserves the initial HLD region pair (`eastus` / `westus3`) and escalates an `allowed-locations` exemption request to platform governance.

* **Good**, because counter-evidence in `ARCH-04` shows `eastus` and `westus3` have no Dedicated Search creation restrictions and `westus3` offers preview `Microsoft Retriever 1`.
* **Bad**, because `sredemo-foundation` enforces `Deny` at the management-group/subscription scope, blocking `rg-ai-accel-dev-eus2` provisioning and threatening the `2027-01-12` Deadline Lane live `gpt-5.x` probes (`CTX-02`).

### Option 3: Cross-Region Primary Search (`westcentralus`) or Shared Sister `eastus2` Foundry Accounts

Splits Search into `westcentralus` or shares approved existing Foundry accounts in `eastus2`.

* **Good**, because counter-evidence shows reusing existing `eastus2` accounts requires zero new `AIServices` provisioning.
* **Bad**, because sharing sister demo/workload accounts violates VNet/Private Endpoint isolation (`snet-foundry-agents` is 1:1 per Foundry account), mixes TPM quotas, and violates read-only non-mutation boundaries (`DL-01` §2–§3).

## Architecture Diagram (Mermaid)

```mermaid
flowchart TB
    Policy["Caldova Azure Policy Guardrails (Deny)<br/>sredemo-foundation: allowed-locations = eastus2, westcentralus (+global)<br/>Mandatory Tags: owner | tier (dev/stg/prod) | service=ai-accelerators"]

    subgraph Primary["Primary Region: eastus2 (rg-ai-accel-{env}-eus2)"]
        VNet["Spoke VNet: 10.20.0.0/16 (192.168.0.0/24 Forbidden)<br/>snet-aca .0.0/23 | snet-apim .2.0/26 | snet-foundry-agents .3.0/24 | snet-pe .4.0/24 | snet-runners .5.0/27"]
        FoundryPri["aif-accel-{env}-eus2 (AIServices S0, 0 PTU)<br/>GlobalStandard GA: gpt-5.4 | gpt-5.6-sol | gpt-5.4-mini | model-router | text-embedding-3-large"]
        SearchPri["srch-accel-{env}-eus2 (Foundry IQ 2026-10-01 GA)<br/>dev: Basic (1 replica) | stg/prod: Standard S1 (2 replicas ZRS)<br/>No S3 High Density / No Dedicated Tier"]
        CosmosPri["Dual Cosmos Accounts (eastus2 Primary)<br/>cosmos-accel-state-* + cosmos-pii-vault-*"]
        Budget["Microsoft.Consumption/budgets<br/>dev: $1,500 | stg: $2,750 | prod: $5,000 (70/90/100% + Forecast)"]
    end

    subgraph Secondary["Secondary Failover Region: westcentralus (stg / prod)"]
        FoundrySec["aif-accel-{env}-wcus<br/>Priority-2 Stateless APIM Inference Pool Target"]
        CosmosSec["Cosmos Secondary Read & Backup Replica"]
    end

    Policy -.->|"Enforced by types.bicep"| Primary & Secondary
    VNet --- FoundryPri & SearchPri & CosmosPri
    FoundryPri -.->|"Stateless 429/5xx Failover"| FoundrySec
    CosmosPri -.->|"Geo-Replication (stg/prod)"| CosmosSec
```

## Risks and Mitigations

| Risk | Likelihood | Impact | Mitigation | Owner |
|---|---|---|---|---|
| Concurrent `accounts/deployments` creation in ARM fails with `409 Conflict` on `aif-accel-*-eus2` | High | Medium | Serialize the 5 deduplicated model deployments using `@batchSize(1)` / incremental mode in `modules/foundry/main.bicep` (`DL-01` §4, `DL-13`). | Squad IaC Author |
| Reasoning-model parameter incompatibility (`temperature` / small `max_tokens`) causes `400` or `finish_reason="length"` on Wave 1/2 cutover | Medium | High | Apply `model_params.py` reasoning floor/multiplier on `release/legacy-2027-01` (`P01-T01`) and assert `finish_reason == "stop"` across live `eastus2` `gpt-5.x` probes (`C-01`). | Squad Implementor |
| Future enterprise corpus growth exceeds `Standard S1` partition/replica capacity in `eastus2` | Low | Medium | Scale within `Standard S1`/`S2` replicas first; if Dedicated Search is ever required, provision Search in policy-permitted `westcentralus` via Private Endpoint (`ARCH-04`). | Squad Azure Architect |
| Hub VNet CIDR overlaps `10.20.0.0/16` during enterprise peering (`stg`/`prod`) | Low | Medium | Parameterize `vnetAddressPrefix` in `main.{stg,prod}.bicepparam` with compile/deploy validation rejecting `192.168.0.0/24` (`DL-13`). | Squad IaC Author |

## Rollback / Exit Strategy

* **Multi-Region / Parameter Re-Targeting:** Primary and secondary locations are parameterized through `AllowedAzureLocation` in `types.bicep` and `main.{dev,stg,prod}.bicepparam`; if the workload later deploys into a different customer tenant with EU (`swedencentral`/`westeurope`) or `eastus`/`westus3` residency policies, updating `AllowedAzureLocation` and `.bicepparam` files re-targets the stack without structural module rewrites.
* **Wave 1/Wave 2 Model Alias Rollback:** `ModelAliasResolver` decouples application code (`MODEL_PLANNER`, `MODEL_SPECIALIST`, `MODEL_SYNTHESIZER`, `MODEL_FAST`, `MODEL_ROUTER`, `MODEL_EMBEDDING`) from physical deployment names (`D5`, `D17`).

## Affected Components

* `infra/bicep/accelerators/types.bicep`, `main.bicep`, and `main.{dev,stg,prod}.bicepparam`.
* `infra/bicep/accelerators/modules/{network,search,foundry,cosmos,budget}/main.bicep`.
* `docs/architecture/accelerator-foundry-iq-target-hld-lld.md` (scheduled post-`G1` errata alignment to `DL-01` §7) and `accelerator_common/foundry/model_aliases.py`.

## More Information

* **Periodic Review Trigger:** Revisit prior to `P04-T09` / `2027-04-09` (`D17` Wave 2 retirement gate) and `P06-T01` (`stg`/`prod` multi-region failover drill into `westcentralus`), or if `sredemo-foundation` policy guardrails change.
* **Supersession Note:** Supersedes the pre-discovery `eastus` (`eus`) / `westus3` (`wus3`) regional baseline in `docs/architecture/accelerator-foundry-iq-target-hld-lld.md` (§2.1, §5.1, §6, §8.1 `ASR-05`); no prior numbered ADR file existed in the repository (`E6`).

> [!CAUTION]
> **Disclaimer:** This agent is an assistive tool only. It does not provide legal, regulatory, architectural, or compliance advice and does not replace architecture review boards, design authorities, technical leadership, legal counsel, or other qualified human reviewers. The output consists of suggested decisions, considered options, consequences, and lineage metadata to support a user's own architecture decision-making. All Architecture Decision Records, supersession lineage, ASR trigger evaluations, and handoff work items generated by this tool must be independently reviewed and validated by appropriate architecture and engineering reviewers before adoption. Outputs from this tool do not constitute architectural approval, design sign-off, or compliance certification.
