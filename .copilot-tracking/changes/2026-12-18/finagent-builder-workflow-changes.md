# RPI Changes: FinAgent builder workflow

## Metadata

* Task ID: `finagent-builder-workflow`
* Related plan: the coordinator-designated, read-only `2026-12-16-accelerator-maf-iq-foundry-upgrade-plan.md`
* Implementation date: 2026-12-18

## Execution Status

* Status: Complete for the focused read-only preview implementation; independent review is pending.
* Declared scope: the separately approved, focused FinAgent-builder workflow task; the parent plan's `P01-T04` and `P02-T06` are context, not completion claims.
* Completed scope markers: the standalone preview task. No parent-plan marker is claimed or changed.
* Remaining active-plan markers: all `P00`–`P06` phases and tasks listed in Remaining Work, as shown by the supplied read-only plan snapshot. The coordinator owns any newer parent state.
* Review readiness: ready for the coordinator's independent code review, not for apply or build.

## Execution Summary

The workflow previews only the reviewed temporary builder. Application cutover, IQ consent, infrastructure apply, image building and publication remain outside this dispatch.

## Completed Work

### Protected preview of the temporary builder

* Related plan context: `P01-T04` and `P02-T06`; neither parent task is complete.
* Files: [.github/workflows/finagent-builder-preview.yml](../../../.github/workflows/finagent-builder-preview.yml), [infra/bicep/finagent-builder/finagent-private-builder.bicep](../../../infra/bicep/finagent-builder/finagent-private-builder.bicep), [infra/bicep/finagent-builder/finagent-private-builder.json](../../../infra/bicep/finagent-builder/finagent-private-builder.json), [scripts/finagent_builder/preview.py](../../../scripts/finagent_builder/preview.py), [scripts/finagent_builder/test_preview.py](../../../scripts/finagent_builder/test_preview.py), [docs/finagent-private-builder-workflow.md](../../../docs/finagent-private-builder-workflow.md).
* The manual-only workflow requires the approved repository and default branch, the existing protected `dev` environment and approved OIDC target, then runs a real provider-level, incremental what-if. It has no apply, build, source-transfer, cleanup or application-deployment action. Its parser fails on unexpected visible changes and reports ignored resources as unverified.
* The reviewed original Bicep SHA-256 is `44F78054A04D61CEBC7E90D4EF0BA584B3E26E3CD9CA9CDA2F31EC3C96470F3C`. The source is byte-identical in this Windows worktree. The reviewed compiled JSON SHA-256 is `3FEC174715BF0C6DC89B936F1624CA98E48BC1C8D721443210D726ACD8176BD4`; the derivative is semantically identical, with only line-ending and final-newline differences.
* This is the explicitly authorized temporary direct-ARM derivative, not promotion of the main AVM stack. The workflow deliberately leaves apply, building and cleanup unavailable until the separate gates are resolved.
* Validation: 19 offline contract tests passed; the reviewed historical response passed the parser with 93 ignored resources; a local, no-restore Bicep compile matched the committed JSON and emitted the existing literal-admin-username warning.

## Implementation-Time Plan Updates

* None. The designated parent plan is read-only and is not copied or modified here.

## Business Alignment

* None.

## Validation Record

| Check | Scope | Status | Evidence or reason |
|---|---|---|---|
| `python -m unittest discover -s scripts\finagent_builder -p 'test_*.py' -v` | Focused workflow | Passed | 19 tests; synthetic cases do not prove live Azure behavior. |
| Historical response parser | Reviewed historical what-if | Passed | 93 ignored resources; not fresh authorization or restoration evidence. An earlier run failed on a masked SSH path; the parser was corrected and the check rerun. |
| `bicep build <file> --no-restore --outfile <scratch>` | Reviewed template | Passed with warning | Locally compiled JSON matched the committed JSON; the existing literal-admin-username linter warning remains. An earlier invocation used unsupported `--file` syntax and failed; the corrected command passed. |
| YAML parse and `bash -n` | Manual trigger, gates, action pins and six shell steps | Passed | Parsed locally; GitHub Actions runtime remains untested. |
| Empty-key executable invocation | Fail-closed entry point | Passed | Exit 1 before an Azure CLI call. |
| Azure login action tag lookup via `gh api` | Optional public revision lookup | Failed | The token encountered organization SAML enforcement. The workflow instead pins the full revision published in GitHub's OIDC documentation; no protection was changed. |
| `actionlint`, Docker and live workflow | End-to-end execution | Unavailable or skipped | `actionlint` and Docker are unavailable locally; dispatch, build, push and Azure mutation were outside this implementation authorization. |

## Pre-Review Reconciliation

* Plan markers and task-local context: the parent plan is read-only; no marker was changed.
* Completed-work entries and handoff prose: current for the separately approved preview task; no parent phase is claimed complete.
* Validation, blockers, remaining work, and follow-up items: current; historical and synthetic evidence are not live proof.
* Review readiness: ready for independent workflow review. The coordinator owns the matching Squad history entry, publication and later gated decisions.

## Blockers

* Coordinator / Deployer: apply remains blocked until they establish fresh target, policy, permissions, quota, SKU, image and conflict checks; the complete presence-preserving subnet snapshot and ETag; supported exact restoration; concurrency control; the retained key; fresh exact what-if; and the encrypted staging, DNS and human gates.
* Coordinator / Deployer: building and pushing remain blocked on an approved, published migrated FinAgent source commit, a Docker-semantics-filtered encrypted context and the subsequent execution gates. Exact restoration of an originally omitted `defaultOutboundAccess` is unproven.

## Remaining Work

* Independent review and coordinator-owned publication remain. No commit, push, pull request, merge, workflow dispatch or Azure mutation was performed.
* Parent plan snapshot, all outside scope and unchecked: `P00` (`P00-T01`, `P00-T02`, `P00-T03`, `P00-T04`, `P00-T05`, `P00-T06`); `P01` (`P01-T01`, `P01-T02`, `P01-T03`, `P01-T04`, `P01-T05`, `P01-T06`); `P02` (`P02-T01`, `P02-T02`, `P02-T03`, `P02-T04`, `P02-T05`, `P02-T06`, `P02-T07`); `P03` (`P03-T01`, `P03-T02`, `P03-T03`, `P03-T04`, `P03-T05`, `P03-T06`); `P04` (`P04-T01`, `P04-T02`, `P04-T03`, `P04-T04`, `P04-T05`, `P04-T06`, `P04-T07`, `P04-T08`, `P04-T09`); `P05` (`P05-T01`, `P05-T02`, `P05-T03`, `P05-T04`); `P06` (`P06-T01`, `P06-T02`, `P06-T03`, `P06-T04`).

## Follow-Up Items

* Coordinator: arrange the independent workflow review and any subsequent publication.
* Deployer: establish the separately required pre-apply and cleanup evidence before any Azure mutation.

## Return-to-Caller State

* Implementation execution status: Complete for the focused preview task; review pending.
* Declared scope: focused preview workflow only; no parent-plan markers completed.
* Validation coverage: offline tests, local template compilation, historical parser and workflow syntax passed; no live workflow or Azure operation.
* Current plan updates: none; the supplied parent plan was not writable.
* Business alignment entries: none.
* Profile and helpers: the caller supplied `gpt-6.1-terra` / `max` / `long_context` for this worker; the host did not expose independent profile or token-window attestation. Two skills were loaded, with zero subagents or optional helpers. Aggregate host tool-call totals were unavailable.
* Pending impactful actions: coordinator-owned publication and merge after required checks/reviews; any later Azure apply, install, image build/push and cleanup remain gated.
* Continuation owner: Squad Coordinator.
