# Financial Research Backend - Dynamic Planning

Backend API for multi-agent financial research with dynamic planning and approval workflow.

## Architecture

This implementation uses the **Microsoft Agent Framework (MAF)** via the local `app.maf` integration layer:

- **MAFDynamicPlanner** - Creates execution plans using ReAct-style prompts
- **MAFOrchestrator** - Executes approved steps via multi-agent collaboration  
- **CosmosDB** - Persists plans, steps, and conversation history
- **Human-in-the-Loop** - Approval workflow for each plan step

## Key Features

✅ **Dynamic Plan Generation** - AI creates structured plans from natural language objectives
✅ **Approval Workflow** - Human approval required before executing each step
✅ **MAF Integration** - Uses `app.maf` wrappers over Microsoft Agent Framework (no duplication!)
✅ **CosmosDB Persistence** - Session-partitioned storage for plans and messages
✅ **Microsoft Agent Framework** - Leverages MAF for agent execution
✅ **Safety Evaluation (new)** - Run Azure AI Red Team scans against any registered agent

## Project Structure

```
backend/
├── app/
│   ├── main.py                    # FastAPI application
│   ├── models/
│   │   └── task_models.py         # Plan, Step, Message models
│   ├── persistence/
│   │   └── finagent_state_repository.py  # Typed FinAgent repository over accelerator_common CosmosStore (+ read-only legacy fallback)
│   ├── services/
│   │   └── task_orchestrator.py   # Bridge MAF workflows ↔ Cosmos
│   ├── routers/
│   │   └── orchestration.py       # API endpoints
│   └── infra/
│       ├── settings.py             # Configuration
│       └── model_params.py         # Model parameter compatibility
├── requirements.txt
└── .env.example
```

## Setup

### 1. Install Dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -c constraints-local-maf128.txt
```

### 2. Configure Environment

```powershell
# Copy example environment file
Copy-Item .env.example .env

# Edit .env with your Azure credentials
notepad .env
```

Required configuration:
- `APIM_GATEWAY_URL` + `APIM_AUDIENCE_SCOPE` - Keyless AI gateway (or `AZURE_AI_PROJECT_ENDPOINT` for a Foundry project endpoint)
- `MODEL_PLANNER` / `MODEL_SPECIALIST` / `MODEL_SYNTHESIZER` / `MODEL_FAST` - Model deployment aliases
- `COSMOSDB_ENDPOINT` - Cosmos DB endpoint URL (keyless: managed identity / developer login, no account key)
- `AZURE_TENANT_ID` / `AZURE_AUTH_CLIENT_ID` - Entra tenant and delegated web API audience
- `ACCELERATOR_STATE_CONTAINER` / `COSMOS_DB_CONTAINER` - Shared state container (all writes) / legacy container (read-only fallback)

Model and Cosmos access use Microsoft Entra ID, not Azure-service keys. The FMP
integration uses the separately configured third-party `FMP_API_KEY`.

Plan approval defaults to required (`REQUIRE_PLAN_APPROVAL=true`), followed by
separate step approvals. The existing `accelerator_state` database must contain
`finagent_sessions`, `maf_checkpoints` and `hitl_approval_audit`. Both approval
containers partition by `/workflow_run_id`; checkpoint TTL is 30 days and audit
has no TTL. The application never creates containers or deletes audit records.
The caller's Cosmos data role needs read/create/replace on checkpoints and
read/create on audit, as well as the existing session access. No automatic
in-memory or file fallback is used if Cosmos is unavailable.

For an explicitly local development run only, native MAF file checkpoint
payloads can be selected before launching the backend:

```powershell
$env:ACCEL_PROFILE = "local"
$env:OBS_ENVIRONMENT = "local"
$env:FINAGENT_CHECKPOINT_STORAGE = "file"
pwsh .\start.ps1
```

The ignored `.finagent-checkpoints` directory is relative to the backend
working directory and contains potentially sensitive research content; secure
its filesystem permissions and reuse the same directory after a restart.
Cosmos still stores session state, conditional checkpoint manifests/claims and
the immutable approval audit. This mode is **not offline** and is not evidence
of Cosmos checkpoint-payload acceptance. It is never selected automatically;
missing or altered local payloads fail closed. Local payloads are not
automatically deleted.

An interrupted decision or uncertain step execution can leave its workflow
locked. Investigate the checkpoint, audit and step state before any operator
recovery; the application does not automatically unlock or replay uncertain
work. Audit records include the validated approver identity and claims hash,
not the bearer token. Sensitive telemetry must be off for an approval.
An authenticated plan owner can inspect
`GET /api/plans/{session_id}/{plan_id}/recovery`: `active_or_interrupted`
does not distinguish a live worker from a stopped one. Stop all relevant
workers and obtain a separate explicit recovery decision before any manual
intervention; inspection itself neither releases the lock nor starts work.
MAF `load` is intentionally restricted to a checkpoint claimed by the
current resume. Read-only lineage inspection is separate; explicit checkpoint
deletion is refused and Cosmos TTL governs cloud checkpoint expiry.

### 3. Run the Server

```powershell
# Start the API server
pwsh .\start.ps1
```

API will be available at:
- **REST API**: http://localhost:8000
- **API Docs**: http://localhost:8000/docs
- **Health Check**: http://localhost:8000/health

## API Endpoints

### Create Plan from Objective
```http
POST /api/input_task
Content-Type: application/json
Authorization: Bearer <delegated-api-access-token>

{
  "description": "Analyze MSFT stock comprehensively",
  "ticker": "MSFT"
}
```

Response: Plan with pending steps

### Get Plan Details
```http
GET /api/plans/{session_id}/{plan_id}
```

### Approve/Reject the Reviewed Plan
```http
POST /api/approve_plan
Content-Type: application/json
Authorization: Bearer <delegated-api-access-token>

{
  "plan_id": "plan-123",
  "session_id": "session-abc-123",
  "approved": true,
  "approval_hash": "<plan_approval_hash from the reviewed plan>"
}
```

### Approve/Reject Step
```http
POST /api/approve_step
Content-Type: application/json
Authorization: Bearer <delegated-api-access-token>

{
  "step_id": "step-123",
  "plan_id": "plan-123",
  "session_id": "session-abc-123",
  "approved": true,
  "approval_hash": "<approval_hash from the reviewed step>"
}
```

### Get Conversation History
```http
GET /api/messages/{session_id}?plan_id={plan_id}
```

## How It Works

### 1. User Submits Objective
```
POST /api/input_task
{
  "description": "Create comprehensive financial analysis for AAPL",
  "ticker": "AAPL"
}
```

### 2. MAF Planner Creates Plan
- **TaskOrchestrator** calls **MAFDynamicPlanner.generate_plan()**
- Planner uses the ReAct-style planning rules to generate 3-6 steps
- Steps stored in CosmosDB with status = `pending`

### 3. User Reviews and Approves the Plan and Steps
Approve the current `plan_approval_hash` first. Save and review any changed
action or feedback before approving a step; changing the plan requires a new
plan approval.
```
POST /api/approve_step
{
  "step_id": "step-1",
  "plan_id": "plan-1",
  "session_id": "session-1",
  "approved": true,
  "approval_hash": "<approval_hash from the reviewed step>"
}
```

### 4. MAF Orchestrator Executes Approved Step
- **TaskOrchestrator** calls **MAFOrchestrator.run_sequential()** (or `run_concurrent()` when needed)
- Appropriate agent executes the step
- Results stored as **AgentMessage** in Cosmos
- Step status updated to `completed`

### 5. Repeat for All Steps
- Each step requires approval before execution
- Full conversation history maintained in Cosmos

## Data Models

### Plan
```python
{
  "id": "plan-123",
  "session_id": "session-abc",
  "user_id": "user123",
  "objective": "Analyze AAPL",
  "status": "pending_approval",
  "steps": [...]
}
```

### Step
```python
{
  "id": "step-1",
  "plan_id": "plan-123",
  "step_number": 1,
  "description": "Fetch company profile",
  "agent_name": "company",
  "status": "pending",
  "required_tools": ["company_profile"]
}
```

### AgentMessage
```python
{
  "id": "msg-456",
  "session_id": "session-abc",
  "plan_id": "plan-123",
  "step_id": "step-1",
  "agent_name": "company",
  "content": "Analysis results...",
  "role": "assistant"
}
```

## MAF Integration

This app **uses** Microsoft Agent Framework through our lightweight `app.maf` layer; we don't duplicate core orchestration primitives:

| Component | MAF Module | Usage |
|-----------|------------|-------|
| Plan Creation | `app.maf.MAFDynamicPlanner` | `await planner.generate_plan()` |
| Step Execution | `app.maf.MAFOrchestrator` | `await orchestrator.run_sequential()` |
| Agent Registry | `app.maf.MAFAgentFactory` | Already integrated |
| Observability | `app.infra.telemetry.TelemetryService` | Already integrated |

## CosmosDB Schema

Container: `memory`  
Partition Key: `/session_id`

Document Types (discriminated by `data_type`):
- `SESSION` - User sessions
- `PLAN` - Execution plans
- `STEP` - Individual plan steps
- `MESSAGE` - Agent conversation messages

## Testing

```powershell
# Run tests
pytest

# With coverage
pytest --cov=app --cov-report=html

# Specific test
pytest tests/test_task_orchestrator.py
```

## Safety Evaluation

You can run Azure AI Evaluation red teaming against any registered agent (planner, summarizer, etc.).

```powershell
# Ensure dependencies are installed
pip install -r requirements.txt

# Authenticate with Azure CLI (required for evaluation SDK)
az login

# Run an evaluation scan against the planner agent and keep a local scorecard
python -m app.evaluation.red_team_runner planner --output planner-redteam.json
```

Optional flags allow you to target specific risk categories, attack strategies, and objective counts:

```powershell
python -m app.evaluation.red_team_runner summarizer `
  --risk-categories violence hateunfairness `
  --strategies easy moderate rot13 `
  --objectives 3 `
  --scan-name "Summarizer red team"
```

By default results are logged to your Azure AI Foundry project. Add `--output` if you also want a local JSON scorecard.

## Development

```powershell
# Format code
black app/

# Lint code
ruff check app/

# Type checking (if using mypy)
mypy app/
```

## Deployment

See main [GETTING_STARTED.md](../GETTING_STARTED.md) for deployment instructions.

## Troubleshooting

### "CosmosDB endpoint not configured"
- Set `COSMOSDB_ENDPOINT` in .env file
- Verify endpoint URL format: `https://<account>.documents.azure.com:443/`

### "agent_framework module not found"
- Install the local MAF package: `cd ../../framework && pip install -e .`
- Verify Python path includes the repository root (so `agent_framework` is discoverable)

### "Agent not found"
- Check agent name matches registered agents
- Verify the MAF orchestrator is initialized

## Architecture Decisions

### Why No BaseAgent Class?
Microsoft Agent Framework already provides `agent_framework.BaseAgent` - we use that.

### Why No AgentFactory Class?
Our `app.maf.MAFAgentFactory` builds native GA MAF `Agent` instances over `accelerator_common.FoundryRuntimeFactory`, so no additional factory layer is needed.

### Why No Custom Planner?
`app.maf.MAFDynamicPlanner` builds on the Microsoft Agent Framework planning utilities, so we reuse it instead of reinventing planning logic.

### What Did We Build?
1. **Data Models** - Our specific Plan/Step/Message schemas
2. **Cosmos Persistence** - Storage layer for our models
3. **TaskOrchestrator** - Bridge between MAF workflows and our Cosmos storage
4. **API Endpoints** - REST API exposing the workflow

**Result**: ~500 lines of code instead of ~2000+ by leaning on Microsoft Agent Framework!
