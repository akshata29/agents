# Quick Start

Run Deep Research locally against the Azure API Management AI gateway with your developer sign-in. There is no API key anywhere in this setup.

## Prerequisites

- Python 3.11 or newer and Node.js 18 or newer
- Azure CLI signed in (`az login`) with access to the gateway audience and to the Cosmos DB and Storage data planes you point at
- An accelerator environment that provides: an APIM AI gateway, a Foundry project, a Cosmos DB account (database `accelerator_state`, container `deep_research_sessions`, partition key `/session_id`), a Storage account with a `research-documents` container, and (for PDF upload) a Document Intelligence resource with a **custom-subdomain** endpoint
- Optional: a Tavily API key if you want the web fallback

## 1. Backend

```powershell
cd deep_research_app/backend
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -c ../../constraints-maf128.txt
copy .env.example .env
```

Edit `.env` (it is git-ignored). The required values are non-secret endpoints and identifiers:

| Setting | Purpose |
| --- | --- |
| `AZURE_AI_PROJECT_ENDPOINT` | Foundry project endpoint |
| `APIM_GATEWAY_URL`, `APIM_AUDIENCE_SCOPE` | AI gateway URL and its token scope (`<app-id>/.default`) |
| `AZURE_TENANT_ID` | Entra tenant used to validate bearer tokens |
| `COSMOSDB_ENDPOINT` | Cosmos DB account endpoint |
| `AZURE_BLOB_STORAGE_NAME` | Storage account name |
| `AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT` | Document Intelligence custom-subdomain endpoint |

Local development without a bearer token (never in a deployed environment):

```powershell
$env:ENVIRONMENT = "development"
$env:ALLOW_DEV_SAMPLE_USER = "true"
$env:OBS_ENVIRONMENT = "local"
```

Start the API:

```powershell
az login
uvicorn app.main:app --reload --port 8000
```

Check `http://localhost:8000/health`. It reports `model_runtime`, `persistence`, `web_search` and `document_upload` readiness without exposing any content.

## 2. Frontend

```powershell
cd deep_research_app/frontend
npm install
npm run dev
```

Open `http://localhost:3000`. The dev server proxies `/api` and `/ws` to `http://localhost:8000`; set `VITE_API_URL` only when the API runs elsewhere (and add the UI origin to `CORS_ORIGINS`).

## 3. First run

1. Open the document manager and upload a PDF, DOCX or text file (up to 10 files per request).
2. Start a research run: enter a topic, choose a depth and the documents to ground it in, and pick `Workflow` (the GA graph), `MAF Workflow` (the same graph) or `Code` (the programmatic pipeline).
3. Watch progress in the execution monitor. The final report lists its sources; export it as PDF, Markdown or HTML.

Without uploaded documents and without the web fallback there is no evidence to research: the run is accepted and then fails at once with an explicit reason, and no model call is made.

## Enable the web fallback (optional, real Tavily)

```powershell
$env:IQ_WEB_FALLBACK = "tavily"
$env:ALLOW_EXTERNAL_DATA_BOUNDARY = "true"   # explicit consent that search queries leave the tenant boundary
$env:TAVILY_API_KEY = "<your key>"           # a Key Vault reference when deployed; never commit it
```

If any of the three is missing the fallback reports itself unavailable; it never substitutes canned content.

## Run the tests

```powershell
cd deep_research_app/backend
pip install "pytest>=8.3,<10" "pytest-asyncio>=0.24"
pytest -q
```

The suite uses test doubles for the model and the Azure services.

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| `401` on every call | No valid Entra bearer token. Send one, or use the local-only development settings above. |
| `503` on `/api/research/start` | The model runtime or persistence is not configured; check `/health` and the settings table. |
| Run ends `failed` with "No evidence source is available" | No documents selected and the web fallback is off. Select documents or enable the fallback. |
| PDF upload fails | `AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT` must be a custom-subdomain endpoint and your identity needs the *Cognitive Services User* role. |
| Upload or session calls fail with `503` | Storage/Cosmos endpoint missing, or your identity lacks data-plane RBAC (*Storage Blob Data Contributor*, *Cosmos DB Built-in Data Contributor*). The application never creates containers. |
| Browser WebSocket closes immediately | The shared auth accepts bearer tokens only and browsers cannot add headers to a WebSocket. The UI falls back to REST polling; a deployed browser client needs MSAL or an auth proxy. |
