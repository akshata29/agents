# accelerator_common

Shared accelerator foundation. P00 shipped the pinned skeleton; P01 adds the behavior below
(nothing here is imported by the apps until P02 cuts each app over atomically).

| Package | Purpose |
|---|---|
| `settings` | `load_feature_flags()` (canonical flags, aliases, stricter-wins), `AcceleratorSettings`, lazy `import_preview()` |
| `identity` | keyless `build_credential()` (UAMI / dev chain, no secrets) and Entra JWT validation via JWKS (`easy_auth`) |
| `foundry` | `ModelRole`, `ModelAliasResolver` (Caldova GA aliases, no-temperature rule, Foundry IQ planner check), `FoundryRuntimeFactory`, `ensure_versioned_agent` |
| `persistence` | keyless async `CosmosStore`; `m365_storage` imports `microsoft_agents` lazily (`[m365]` extra) |
| `observability` | one idempotent `configure_accelerator_observability()`, S1-S12 span helpers, M1-M13 metrics, 3-layer redaction, W3C propagation (baggage off), `TraceLink` |

Legacy builds do **not** import this package; they carry an identical stdlib-only `model_params.py`
(parity-tested in `tests/test_model_params_parity.py`).

Install only into `.venv-maf128` (never `.venv-legacy`). The corporate package
proxy lagged public PyPI at P00 time (it served agent-framework-core 1.27.0 as
latest), so install from public PyPI:

```powershell
py -3.11 -m venv .venv-maf128
.\.venv-maf128\Scripts\python -m pip install --index-url https://pypi.org/simple/ -e .\accelerator_common
```
