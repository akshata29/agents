# Deep Research Backend

FastAPI service that runs Deep Research on the GA Microsoft Agent Framework. See the [top-level README](../README.md) for what the product does, the configuration table and the API summary, and [../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) for the design.

## Run

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -c ../../constraints-maf128.txt
copy .env.example .env     # non-secret settings only; the backend is keyless
az login                   # developer credential for Cosmos DB, Blob Storage, Document Intelligence and the AI gateway
uvicorn app.main:app --reload --port 8000
```

`start.bat` runs the same `uvicorn` command. Open `http://localhost:8000/docs` for the interactive API reference and `http://localhost:8000/health` for readiness.

Install from this directory so the relative `../../accelerator_common` entry in `requirements.txt` resolves.

## Configuration

Copy `.env.example` and fill in the endpoints. There is no API key, SAS token, connection string or client secret in this application:

- Model traffic: `AZURE_AI_PROJECT_ENDPOINT`, `APIM_GATEWAY_URL`, `APIM_AUDIENCE_SCOPE` (Entra token to the APIM AI gateway).
- Cosmos DB: `COSMOSDB_ENDPOINT`, `DEEP_RESEARCH_STATE_DATABASE` (`accelerator_state`), `DEEP_RESEARCH_STATE_CONTAINER` (`deep_research_sessions`). The container must exist (partition key `/session_id`); the app never creates it.
- Uploads: `AZURE_BLOB_STORAGE_NAME`, `AZURE_STORAGE_CONTAINER` (`research-documents`, must exist), `AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT` (custom-subdomain endpoint).
- Web fallback (optional, real Tavily): `IQ_WEB_FALLBACK=tavily`, `ALLOW_EXTERNAL_DATA_BOUNDARY=true`, `TAVILY_API_KEY` (a Key Vault reference when deployed; never commit it).
- Local development without a bearer token: `ENVIRONMENT=development`, `ALLOW_DEV_SAMPLE_USER=true`, `OBS_ENVIRONMENT=local`.

`removeenv.ps1` clears these process-level variables from a PowerShell session.

## Test

```powershell
pip install "pytest>=8.3,<10" "pytest-asyncio>=0.24"
pytest -q --asyncio-mode=auto
```

The tests use doubles for the model and Azure services. Run them from this directory.

## Retained rollback evidence

`constraints-legacy.txt` and `app/maf/model_params.py` document the retired pre-GA stack and the earlier model-parameter rules. They are kept as frozen history and are not used by the running application; do not edit or install them.

## Deployment

Build and deployment wiring for the migrated service (container build context, managed identity and RBAC, Key Vault references, Cosmos settings) is a separate step tracked in the migration change record. The repository-root `deploy.ps1`/`deploy.bat` scripts predate the keyless design and are not supported for this backend.
