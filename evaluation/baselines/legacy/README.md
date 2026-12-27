# Legacy baselines

Live baselines are written **only** by live server runs against Caldova (tenant
`<environment-id>`), never by offline stubs, replays or canned outputs.

* `scripts/smoke/legacy_blackbox_smoke.py` drives the real running legacy app servers (which call real
  Azure OpenAI / Foundry deployments, keyless Entra auth) and writes `baseline_manifest.json` plus
  `live/<app>.json` only after every selected app was reached and exercised live.
* `scripts/smoke/legacy_gpt5_probe.py` makes one real completion per app against a live deployment.
* When no live endpoint/server is reachable both scripts exit `2` with
  `status: "not_run_live_endpoint_required"` and write nothing. A missing `baseline_manifest.json`
  therefore means "no live baseline has been captured yet" - not a pass.
* `legacy_symbol_inventory.json` is a static source inventory (not a behavioral baseline).
