# Deep Research Documentation

Four short references describe the migrated (GA Microsoft Agent Framework) Deep Research application.

## Document map

- **[QUICKSTART.md](QUICKSTART.md)**: local setup, the keyless configuration, and a first run.
- **[ARCHITECTURE.md](ARCHITECTURE.md)**: components, data flow, persistence, identity, telemetry and the privacy posture.
- **[DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md)**: the two execution modes, the GA APIs the code uses, extension points and testing.

The application overview, the configuration table and the API summary live in the [top-level README](../README.md).

## Screenshots

[`images/`](images/) holds screenshots captured before the migration. They show the earlier UI, including a mode labelled "Workflow Engine (Declarative YAML)"; that mode now runs the same GA graph as `maf-workflow` (the YAML engine was removed). The `yaml_*` and `execution_mode_workflow_engine.png` images are retained only as history.

## Getting support

1. Start with the troubleshooting table in `QUICKSTART.md`.
2. `GET /health` reports content-free readiness for the model runtime, persistence, web fallback and document upload.
3. Backend logs carry execution ids, counts and error *types* only; they never contain prompts, topics, document names, URL queries or model output.
4. File an issue in the repository if a problem persists.
