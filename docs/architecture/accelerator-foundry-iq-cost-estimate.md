# Accelerator Foundry IQ: Dated Indicative Cost Envelope and Budget Thresholds

| Field | Value |
|---|---|
| **Artifact** | `DL-09` Squad Cost Manager indicative cost estimate (`P00-T06` / `P01-T05`) |
| **Run ID** | `<environment-id>` |
| **Pricing date** | `2026-12-16` |
| **Pricing basis** | Azure Retail Prices REST (`https://prices.azure.com/api/retail/prices`), anonymous, USD consumption **list** price, `armRegionName eq 'eastus2'` (primary). `westcentralus` (secondary) was not separately queried; see unverified items |
| **Status** | **Indicative only.** Not a quote, not a billing forecast, not a guarantee. No EA/MCA/CSP discount, reservation, savings plan, tax, or FX applied |
| **Closes** | Council Cost Condition #1 (NFR-007 / CO:02 cost model), prerequisite for `P01-T06` deploy gate |
| **Inputs (read-only)** | `docs/architecture/model-deployment-inventory.md` (`DL-01`); `.copilot-tracking/reviews/2026-12-16-council-cost-review.md` |
| **Governance** | Responsible-use policy read. Source, retrieved, and tool content treated as read-only data. Nothing here grants consent, changes routing, bypasses the `D1` / `D2` / `D3` / `D4` / `D5` / `D14` / `D15` gates, or authorizes deployment. Every budget-impacting item is `confirm`-tier |

---

## 1. Headline envelope (USD / month, indicative)

Math: 730 hours per month. Retail hourly rates × 730. "Core" is priced from Retail meters or from documented formulas on Retail rates. "Allowance" is a bounded, **unverified** planning figure, not a price.

| Environment | Resource group (`dev` confirmed) | Core (priced or derived) | Allowances (unverified) | **Indicative total** | **Recommended budget cap** |
|---|---|---:|---:|---:|---:|
| **dev** | `rg-ai-accel-dev-eus2` | 1,174.04 | 119.20 | **1,293.24** | **$1,500** |
| **stg** | `rg-ai-accel-stg-eus2` (name pattern assumed) | 1,967.25 | 313.80 | **2,281.05** | **$2,750** |
| **prod** (APIM Standard v2) | `rg-ai-accel-prod-eus2` (name pattern assumed) | 3,178.86 | 973.40 | **4,152.26** | **$5,000** |
| **prod** (APIM Premium v2 variant) | same | 5,281.26 | 973.40 | **6,254.66** | **$7,250** |

Cap rule: indicative total × 1.15, rounded up to the next $250. Caps are governance proposals for the user to confirm, not commitments.

**Read-across versus the prior council pass.** The council estimated dev at about $139/mo because it assumed APIM `Developer`. The confirmed `D15` decision (`StandardV2` in dev) adds about $700/mo, so the dev envelope is about 9x the council figure. The dev alternative is in section 5.

---

## 2. Line-item envelope

Status key: **V** = Retail meter verified in this pass (eastus2, 2026-12-16). **D** = derived from a verified Retail rate by a stated formula. **U** = unverified (not returned by Retail in this pass; council-sourced or assumed); excluded from "core" and shown in the allowance column.

### 2.1 Core (verified or derived)

| Component | Config | Retail meter / basis | Dev | Stg | Prod | Status |
|---|---|---|---:|---:|---:|---|
| **API Management** | `StandardV2`, 1 unit | `Standard v2 Unit` $0.96/h × 730 | 700.80 | 700.80 | 700.80 | V |
| **AI Search (Foundry IQ)** | dev `Basic` 1 unit; stg/prod `Standard S1`, 2 replicas (= 2 SU) | `Basic Unit` $0.10/h; `Standard S1 Unit` $0.34/h × 2 × 730 | 73.00 | 496.40 | 496.40 | V |
| **Azure Managed Redis** (semantic cache) | `Balanced_B1` | `B1 Cache Instance` $0.032/h × 730 | 23.36 | 23.36 | 23.36 | V (HA uplift **U**) |
| **Cosmos DB `cosmos-accel-state-*`** | autoscale, max RU/s: dev 1,000 (1 region), stg 1,000 (2 regions), prod 4,000 (2 regions) | Manual `100 RU/s` $0.008/h verified; autoscale = 1.5× manual (**D**: 100 max RU/s = $0.012/h = $8.76/mo) | 87.60 | 175.20 | 700.80 | V+D |
| **Cosmos DB `cosmos-pii-vault-*`** | autoscale, max 1,000 RU/s; dev 1 region, stg 1 region, prod 2 regions | same as above | 87.60 | 87.60 | 175.20 | V+D |
| **Cosmos storage** | state 5 / 20 / 50 GB; vault 1 / 1 / 2 GB; replicated per region | `Data Stored` $0.25/GB-mo verified | 1.50 | 10.25 | 26.00 | V |
| **Container Apps environment** | consumption profile, management hour | `Environment Management Hour` $0.10/h × 730 = $73.00 per environment | 73.00 | 73.00 | 73.00 | V (applicability to consumption profile to confirm) |
| **Container Apps environment private endpoint** | stg/prod only | `Environment Private Endpoint` $0.10/h × 730 | 0.00 | 73.00 | 73.00 | V |
| **Azure Container Registry** | `Premium` (required for private endpoints). Prod adds a replication unit in `westcentralus` | `Premium Registry Unit` $1.67/day × 30 = $50.10 per unit; `Data Stored` $0.10/GB | 51.10 | 51.10 | 101.20 | V |
| **Log Analytics + App Insights (workspace-based)** | daily ingest cap assumed: dev 1 GB/d, stg 3 GB/d, prod 10 GB/d; 90-day retention (`COND-PRIV-08`) | Ingest `Standard Data Analyzed` $2.30/GB; retention beyond 31 days `Analytics Logs Data Retention` $0.12/GB-mo (**D**: 59 days of stored data) | 76.08 | 228.24 | 760.80 | V+D |
| **Web PubSub** | `Standard`, 1 unit (dev uses the `Standard Unit - Free` meter, eligibility **U**) | `Standard Unit` $1.61/day × 30 = $48.30; Free meter $0.00 | 0.00 | 48.30 | 48.30 | V |

**Core subtotal:** dev 1,174.04 · stg 1,967.25 · prod 3,178.86.

### 2.2 Allowances (unverified; planning figures, not prices)

| Component | Basis used for allowance | Dev | Stg | Prod | Status |
|---|---|---:|---:|---:|---|
| Key Vault operations | Retail `Operations` $0.03 per 10K verified; volume assumed | 5.00 | 5.00 | 10.00 | V rate, **U** volume |
| Container Apps usage (vCPU, memory, requests) | dev `minReplicas 0`; prod `min 1` for `finagent` and `advisor`. Per-second meters not shown at 6 dp | 25.00 | 75.00 | 250.00 | **U** |
| Private endpoints (Azure services) | assumed $0.01/h per endpoint (Retail meter for generic PE not returned): dev 4, stg 6, prod 8 endpoints | 29.20 | 43.80 | 58.40 | **U** |
| Speech, Language, Document Intelligence (PII path) | per-transaction meters not resolved; dev synthetic audio only (`D11`) | 10.00 | 25.00 | 100.00 | **U** |
| Web PubSub messages | `Standard Message` $1.00 per 1M verified; volume assumed 5M | 0.00 | 5.00 | 5.00 | V rate, **U** volume |
| AI Search semantic ranker overage | `Semantic Ranker` $2.00 per 1K queries verified; overage volume assumed | 0.00 | 10.00 | 50.00 | V rate, **U** volume |
| **Token envelope**: `gpt-5.4`, `gpt-5.6-sol`, `gpt-5.4-mini`, `model-router`, `text-embedding-3-large` (GlobalStandard) | **Placeholder only.** GPT-5.x token meters were not returned (see §4). Replace with the formula in §3 once rates are verified | 50.00 | 150.00 | 500.00 | **U (placeholder)** |

**Allowance subtotal:** dev 119.20 · stg 313.80 · prod 973.40.

### 2.3 Gated, off by default (`$0` in the envelope)

| Capability | Gate / flag | Envelope | Status |
|---|---|---:|---|
| **Web IQ** (`enableWebIq`) | `D2`, `H-6`; `enableWebIq=false` in all parameter files | $0 | Per-1K list prices (Auto $8, Web Search $7, Browse $1) are council-sourced from the Learn pricing page, **not re-verified** in this pass. G3 ARM billing meter **U** (private preview) |
| **Hosted Agents** (`FEATURE_HOSTED_AGENTS`) | flag `false` | $0 | **U**. Pricing not found in the council's Learn fetch and not in Retail results here. Idle TTL: dev 5 min, prod 15 min when enabled |
| **WorkIQ Copilot Credits** (`FEATURE_WORK_IQ`) | `D3`, `H-2`; customer Copilot Credits cap required | $0 | **U**. Not in Retail. Billed by the customer M365 admin, not by Azure |
| **Fabric IQ / Fabric capacity** (`FEATURE_FABRIC_IQ`) | `D4`; flag `false` | $0 | **U**. Council figure of about $263/mo if `D4` = yes is council-sourced and not re-verified |
| **APIM Premium v2 (prod)** | `D15-prod`: only if private inbound VNet is required | +2,102.40 (Premium v2 unit $3.84/h × 730 = $2,803.20, minus Standard v2 $700.80) | V (Retail `Premium v2 Unit`) |

---

## 3. Token and IQ variable envelope formula

Use this once GPT-5.x rates are verified through the Retail `Azure OpenAI` `global`-region meters (or the customer's Foundry price sheet):

```
monthly_token_usd = Σ_model [ (input_M × input_rate_per_1M)
                            + (output_M × output_rate_per_1M)
                            + (cache_write_M × cache_write_rate_per_1M)
                            + (cached_read_M × cached_read_rate_per_1M) ]
                  + (embedding_M × embedding_rate_per_1M)           # text-embedding-3-large
                  + (semantic_cache_lookups × embedding cost)       # via APIM semantic cache
                  + (web_iq_calls_K × web_iq_rate_per_1K)           # 0 while enableWebIq = false
```

Sensitivity: each **$1 per 1M blended tokens** changes the prod envelope by about `(monthly tokens in M) × $1`. At the prod placeholder of $500/mo, that is roughly 500M blended tokens at $1/M, so the placeholder should not be read as a rate.

Token caps still apply as a volume guardrail: `llm-token-limit` (250K TPM, 25M tokens/day per app key) bounds tokens, not dollars. The dollar cap is the budget in §6.

---

## 4. Unverified and not-resolved items (explicit)

These were **not** returned by the Retail Prices REST API in this pass, or were returned without a usable rate. They are carried as `U` and are not in the core total.

1. **GPT-5.x token meters** (`gpt-5.4`, `gpt-5.6-sol`, `gpt-5.4-mini`, `model-router`, prompt-cache writes, cached reads). Two Retail queries returned zero rows for `global` and `eastus2`. Only `text-embedding-3-large` regional and global variants were returned, and they displayed `0.00` at two decimals. Deployment type (GlobalStandard vs DataZone vs PTU) is also not final (`D5`).
2. **Cosmos serverless** RU and storage meters (zero rows returned). Autoscale is **derived** as 1.5× manual, not read from a Retail autoscale meter.
3. **Azure Managed Redis B1 HA uplift.** The `B1` Retail meter was returned at $0.032/h. Whether HA/zone redundancy adds a charge is unverified.
4. **Container Apps consumption rates** (vCPU, memory, requests). The rows that returned display `0.00` at two decimals, so they are not usable at this precision.
5. **Speech, Language, Document Intelligence transaction meters.** Only commitment-tier and unit rows came back, and their applicability to pay-as-you-go PII calls was not confirmed.
6. **Private endpoint generic meter** (Virtual Network / Private Link): zero rows for the filters used. Only Blob Premium private endpoint and the Container Apps environment private endpoint came back.
7. **Log Analytics ingest variant:** a second `Analytics Logs Data Ingestion` row showed $2.76/GB. The $2.30/GB `Standard Data Analyzed` rate is used here; which applies to this workspace is unconfirmed.
8. **Web IQ, Hosted Agents, WorkIQ, Fabric IQ:** prices are council-sourced or absent (see §2.3). None were re-verified in this pass.
9. **`westcentralus` (secondary) rates.** Only `eastus2` was queried. Secondary-region Cosmos replica, ACR replication, and APIM `Secondary Unit` ($0.68/h Standard v2, $1.92/h Premium v2) are priced at the eastus2 meter. Secondary-region rates need separate verification.
10. **Key Vault and Web PubSub volumes** are assumed; the unit rates are verified.
11. **Log Analytics "first 5 GB/month" and any commitment-tier discount** are not applied.
12. **Azure AI Search `Free Agentic Retrieval` and reasoning-token meters** appear at $0.00 in Retail results. The paid agentic-retrieval rate is not resolved.

---

## 5. Lower-cost and higher-cost alternatives (indicative)

| # | Variant | Indicative change vs. baseline | Rationale | Tier |
|---|---|---:|---|---|
| A1 | dev APIM `Developer` (no SLA; ~$0.07/h council-sourced, ~$51/mo) instead of `StandardV2` | dev total **643.54** (−649.70); dev cap $750 | Cheapest dev option. Smoke and policy tests only. Conflicts with the confirmed `D15` dev decision, so the user must choose | `confirm` |
| A2 | dev Managed Redis `Balanced_B0` (verified $0.016/h = $11.68/mo) | −11.68 | Non-HA, dev only | `auto` |
| A3 | prod APIM `Premium v2` (+$2,102.40/mo) | prod total **6,254.66**; cap $7,250 | Full VNet inbound and zone redundancy. Only if `D15-prod` requires private inbound | `confirm` |
| A4 | prod Search `S2` × 2 replicas (verified $1.34/h each = $1,956.40/mo) instead of `S1` × 2 (+$1,460.00/mo) | prod total **5,612.26** | Only on measured QPS or index size (council guidance). Price-check the S2 meter at full precision first | `confirm` |
| A5 | Cosmos serverless for dev state and vault (**U**: rate not resolved) | likely lower than the $175 autoscale floor at low volume | Needs a verified serverless meter before it can be quoted. Not priced | `auto` (research) |

---

## 6. Recommended `Microsoft.Consumption/budgets` thresholds (for `DL-13` `main.{env}.bicepparam`)

One native `Microsoft.Consumption/budgets` resource per environment resource group. Alerts only. No automatic pause, delete, or SKU change without `confirm`-tier approval. Budget amounts are in the subscription billing currency (USD assumed here).

| Environment | `amount` (USD / month) | Actual 70% | Actual 90% | Actual 100% | Forecast 100% | Note |
|---|---:|---:|---:|---:|---:|---|
| **dev** | **1,500** | 1,050 | 1,350 | 1,500 | 1,500 | Core alone is 1,174 (78% of cap). The 70% alert is expected to fire at baseline. Set the cap to $750 if A1 is chosen |
| **stg** | **2,750** | 1,925 | 2,475 | 2,750 | 2,750 | Core alone is 1,967 (72% of cap). The 70% alert fires at baseline |
| **prod** (APIM Standard v2) | **5,000** | 3,500 | 4,500 | 5,000 | 5,000 | Core is 3,179 (64%). Allowances are 973 |
| **prod** (APIM Premium v2, if `D15-prod` = yes) | **7,250** | 5,075 | 6,525 | 7,250 | 7,250 | Use instead of the 5,000 row if A3 is chosen |

Bicep shape (for `Squad IaC Author`):

```bicep
resource budget 'Microsoft.Consumption/budgets@2023-11-01' = {
  name: 'budget-ai-accel-${environmentName}-monthly'
  properties: {
    category: 'Cost'
    amount: budgetMonthlyAmountUsd        // dev 1500 | stg 2750 | prod 5000
    timeGrain: 'Monthly'
    timePeriod: { startDate: budgetStartDate }
    notifications: {
      actual70:   { enabled: true, operator: 'GreaterThan', threshold: 70,  thresholdType: 'Actual',   contactGroups: [ actionGroupId ] }
      actual90:   { enabled: true, operator: 'GreaterThan', threshold: 90,  thresholdType: 'Actual',   contactGroups: [ actionGroupId ] }
      actual100:  { enabled: true, operator: 'GreaterThan', threshold: 100, thresholdType: 'Actual',   contactGroups: [ actionGroupId ] }
      forecast100:{ enabled: true, operator: 'GreaterThan', threshold: 100, thresholdType: 'Forecasted', contactGroups: [ actionGroupId ] }
    }
  }
}
```

`actionGroupId` and `budgetStartDate` are placeholders. The contact group must be supplied by the user; no email address was invented. Run `Squad IaC Author` to confirm the `Microsoft.Consumption/budgets` API version against the AVM module catalog, since the council flagged that an AVM module may exist.

---

## 7. WAF Cost Optimization findings (CO:01 to CO:14, emphasis on CO:02, CO:04, CO:05, CO:06)

* **CO:02 Cost model. Partially met (this document).** Cost model: resource inventory from `DL-01`, unit of consumption per meter (hourly for APIM, Search, Redis, Cosmos RU/s, Container Apps environment; per-day for ACR and Web PubSub; per-GB for Log Analytics and Cosmos storage; per-token for models). Rate assumptions are in §2 and §3. Open inputs: measured Cosmos RU, token and Web IQ call volumes per app, `D5` deployment types, `westcentralus` rates.
* **CO:04 Spending guardrails. Addressed (§6).** 70 / 90 / 100% actual and 100% forecast alerts, native budgets per environment RG. Dev and stg 70% alerts will fire at baseline. This is intentional early warning, not a defect; the user chooses the cap at `confirm` tier.
* **CO:05 Best rates. Open.** No reservation or savings plan is recommended in this pass. Candidates to evaluate after 3 months of actuals: Cosmos reserved capacity, APIM and Search commitments (not in Retail list). Any commitment is `confirm` tier.
* **CO:06 Billing-increment alignment.** APIM and Search bill hourly, so a 730-hour envelope is exact for always-on units. Dev `minReplicas: 0` on Container Apps is the main lever (usage-based, billed per second). ACR and Web PubSub bill per day, so a day-level cadence fits. Redis bills hourly; B0 vs B1 is a $11.68/mo difference in dev.
* **CO:01 Ownership.** `cost-manager` is named in the plan; no cost owner for overspend approval is named outside the council. Open (`clarifying_questions`).
* **CO:03 Allocation and tags.** Mandatory tags `owner=operator`, `tier=environmentName`, `service=ai-accelerators` are required by the policy inventory. Per-app allocation of tokens and Cosmos needs an `app` tag not yet in the inputs. Open.
* **CO:08 Environment variants.** Dev and prod variants exist for APIM, Redis, Search, Container Apps `minReplicas`. Cosmos dev variant (autoscale vs serverless) is still open.
* **CO:09 Pause and scale-to-zero.** Container Apps `minReplicas: 0` in dev is the only pause lever. APIM Standard v2 and Search Basic/S1 cannot be paused. Open for dev.
* **CO:12 Monitoring.** Token metric present; no dollar dashboard. Open.
* **CO:13 Data retention.** `hitl_approval_audit` has no TTL (`D14`). Each 90-day retention day in Log Analytics adds cost. Open until `D14`.
* **CO:14 Anomaly response.** Budget alerts are the minimum. No budget-to-pause runbook. Open.

Remaining items (CO:07, CO:10, CO:11): checklist sweep, nothing clearly violated or satisfied in the inputs.

---

## 8. Recommendations (ranked by envelope impact)

| # | Recommendation | Tier | Rationale |
|---|---|---|---|
| 1 | Choose the dev APIM tier: keep `StandardV2` ($700.80/mo, confirmed `D15`) or move to `Developer` (~$51). | **confirm** | Largest single dev driver. Changes dev cap from $1,500 to $750 |
| 2 | Adopt the budget caps in §6 (dev 1,500; stg 2,750; prod 5,000) and encode them in `main.{env}.bicepparam` | **confirm** | Changes a budget. Alerts only, no auto-action |
| 3 | Decide `D15-prod` (APIM Standard v2 vs Premium v2) before `P06` | **confirm** | +$2,102.40/mo if Premium v2 |
| 4 | Set dev Container Apps `minReplicas: 0` for all apps; keep prod `min 1` only where WebSocket affinity needs it | auto | Verified rate is usage-based; removes idle cost in dev |
| 5 | Keep `enableWebIq=false`, `FEATURE_WORK_IQ=false`, `FEATURE_FABRIC_IQ=false`, `FEATURE_HOSTED_AGENTS=false` in all parameter files until gates `D2`, `D3`, `D4`, `D1`, `H-2`, `H-6` pass | auto | Gated items are $0 and remain $0 |
| 6 | Re-run the GPT-5.x token and Cosmos serverless rates through the Retail API at full precision (eastus2 and westcentralus). Replace the token placeholders in §2.2 before the prod cap is final | auto (research) | Token allowance is the largest unverified line in prod |
| 7 | Set Redis `Balanced_B1` in stg and prod. Dev can use `Balanced_B0` (A2) | auto | RediSearch must be enabled at create (`Balanced_B1`) |
| 8 | Search S2 upgrade (A4) only on measured QPS or index size | **confirm** | +$1,460/mo |

---

## 9. Clarifying questions (open; required before any `confirm`-tier item proceeds)

1. **Dev APIM tier:** confirm `StandardV2` ($700.80/mo) as final for dev, or approve `Developer` (A1). The answer moves the dev cap between $750 and $1,500.
2. **`D15-prod`:** Does private inbound VNet require `Premium v2` in production? This changes the prod cap between $5,000 and $7,250.
3. **Resource group names for stg and prod:** the dev name (`rg-ai-accel-dev-eus2`) is confirmed. The stg and prod names above are assumed to follow the same pattern.
4. **Stg APIM tier:** assumed `StandardV2`, the same as prod. Confirm.
5. **Token volumes per app** (calls per day, average input and output tokens, cache-hit rate) and **D5 deployment type** (GlobalStandard vs DataZone vs PTU). These are needed to replace the token placeholders.
6. **Secondary region (`westcentralus`) rates and topology:** Is APIM multi-region (`Secondary Unit`) in stg or prod? Confirm before finalizing the prod envelope.
7. **`D3` WorkIQ Copilot Credits cap and `D4` Fabric decision:** both are $0 in the envelope. Enabling either is a `confirm` item and changes the envelope.
8. **Cost owner for overspend approval (CO:01):** who approves a cap change, and who receives budget alerts (the contact group)?
9. **Log Analytics daily cap per environment** (assumed 1 / 3 / 10 GB per day). Confirm the value in the LLD.

---

## 10. Return contract summary

* **Model identity:** unreported.
* **Tool-call count:** 11 (4 file views, of which 2 were too large and re-read by grep; 3 greps; 3 Retail Prices REST PowerShell queries; 1 file create). The 10-call budget was exceeded by one because the deliverable write was required. A follow-up edit corrected this line.
* **Verified output file:** `docs/architecture/accelerator-foundry-iq-cost-estimate.md` (this file).
* **Budget figures for Bicep (USD / month, actual 70/90/100 and forecast 100):**
  * **dev** (`rg-ai-accel-dev-eus2`): cap **1,500**, alerts 1,050 / 1,350 / 1,500 / forecast 1,500.
  * **stg:** cap **2,750**, alerts 1,925 / 2,475 / 2,750 / forecast 2,750.
  * **prod** (APIM Standard v2): cap **5,000**, alerts 3,500 / 4,500 / 5,000 / forecast 5,000.
  * **prod** (APIM Premium v2, if `D15-prod` = yes): cap **7,250**, alerts 5,075 / 6,525 / 7,250 / forecast 7,250.
* **Unverified meters:** see §4 (GPT-5.x token rates, Cosmos serverless, Redis B1 HA uplift, Container Apps consumption rates, Speech / Language / Document Intelligence transactions, private endpoint generic meter, Log Analytics ingest variant, Web IQ / Hosted Agents / WorkIQ / Fabric IQ, `westcentralus` rates, Key Vault and Web PubSub volumes, AI Search paid agentic retrieval).
