# IQ research and evaluation

The **IQ Sources** tab exposes optional, authenticated public-source searches.
It reports configuration separately from live verification. An approved
research-plan step may explicitly select one IQ tool; unapproved enrichment is
never added automatically.

Foundry IQ uses `azure.search.documents.knowledgebases.aio.KnowledgeBaseRetrievalClient`
with the Search `2026-10-01` knowledge-base retrieve API and extractive
references from a configured public SEC corpus. Web IQ uses the Foundry
Responses API `web_search` tool through APIM and returns search-result
snippets, not generated text presented as source content. Web results may
come from the provider's cache.

The initial approved SEC corpus contains one MSFT annual filing. Foundry IQ
filters by the requested ticker and rejects mismatched returned metadata;
other tickers have no coverage until approved filings are ingested.

Work IQ's selected-file mode calls `fetch` and `fetch_blob` on the native
`https://workiq.svc.cloud.microsoft/mcp` server. These operations are
Graph-backed reads of an explicitly approved text file, **not Microsoft 365
Copilot semantic retrieval**; PDF and Office documents are not supported in
this mode. The separate native Work IQ MCP `retrieve` mode is preview. It
requires explicit approval of both the preview and `WorkIQAgent.Ask`, which
Microsoft describes as granting read **and write** access. The application
calls only `retrieve`, restricts it to the approved SharePoint URL and rejects
results outside that scope; it never enables the permission or calls write
tools itself. The recorded security baseline excludes `WorkIQAgent.Ask`, so
this mode remains disabled without a separately approved exception.

Fabric IQ uses the published Fabric data-agent MCP endpoint at
`https://api.fabric.microsoft.com/v1/mcp/workspaces/{workspaceId}/dataagents/{agentId}/agent`.
Its generated answer is labelled as such, not as independently verified
source data. Keep the approved market-only workspace and semantic model IDs in the
environment as `IQ_FABRIC_APPROVED_WORKSPACE_ID` and `IQ_FABRIC_APPROVED_MODEL_ID`.
A configured data-agent ID does not
prove that its published definition uses only that model. Consequently the
Fabric adapter currently **denies every query before delegated Fabric-token
acquisition or an MCP call**, even if its flags are enabled. It cannot be
enabled by an approval-reference string or other configuration.

Microsoft's [Data Agent definition API](https://learn.microsoft.com/en-us/rest/api/fabric/dataagent/items/get-data-agent-definition)
requires `Item.ReadWrite.All` and read/write item access; those permissions
are not approved for this application. The
[published definition format](https://learn.microsoft.com/en-us/rest/api/fabric/articles/item-management/definitions/data-agent-definition)
identifies sources in `Files/Config/published/*/datasource.json` by
`workspaceId`, `artifactId` and `type`. Verification must bind the export to
the actual published agent and show exactly one `semantic_model` source with
the approved IDs. No real agent or published source evidence exists yet.
Activation requires a reviewed way to keep that binding current, including
protection against republishing after verification. Do not grant extra
permissions merely to remove this gate. Neither connector substitutes sample
data when unavailable.

Foundry citations label the Azure network path `azure_network_unverified`;
local public endpoints are permitted, and this label does not claim that the
request used a private VNet.

Both searches require the shared IQ policy flags, keyless access to the
configured services, managed PII redaction and Prompt Shields, and successful
Cosmos evidence writes. The UI lists missing configuration. Requests contain
only a ticker and a fixed public-research question; free-text client data is
not accepted. Search results are screened, redacted, cited and audited before
being returned. Protected knowledge sources remain disabled until delegated
access and the ACL canary have been independently verified.

The optional configuration names are `IQ_FOUNDRY_ENDPOINT`,
`IQ_FOUNDRY_KNOWLEDGE_BASE`, `IQ_FOUNDRY_KNOWLEDGE_SOURCE`,
`IQ_FOUNDRY_CONTENT_FIELD`, `IQ_LANGUAGE_ENDPOINT`,
`IQ_CONTENT_SAFETY_ENDPOINT`, `IQ_PRINCIPAL_HMAC_SECRET_URI` and
`IQ_CITATIONS_CONTAINER`. Delegated connectors additionally use
`IQ_OBO_CLIENT_ID`, `IQ_OBO_MANAGED_IDENTITY_CLIENT_ID` and an existing
managed-identity federated credential. Work IQ requires the data owner to set
`IQ_WORK_APPROVED_PATHS` to exact permitted resource paths. Preview semantic
retrieval additionally requires `FEATURE_WORK_IQ_PREVIEW=true`,
`IQ_WORK_RETRIEVAL_SCOPE_URL`, `IQ_WORK_RETRIEVAL_PREVIEW_ACCEPTANCE_ID`,
and `IQ_WORK_RETRIEVAL_EXCEPTION_ID`, all set only after the named approvals.
The reviewed `iq_work_read` workflow step remains file-read only. Distinct
`iq_work_retrieve` and `iq_m365_retrieve` workflow tools require their
separate configuration, approval gates, and normal reviewed step approval.
The planner and adapter both require the Microsoft 365 exact-document list.
Microsoft 365 Copilot
Retrieval also requires `IQ_M365_RETRIEVAL_APPROVED_DOCUMENTS`: a JSON array
of objects containing the approved `drive_id`, `item_id`, and `name` for
each file directly inside `IQ_M365_RETRIEVAL_SCOPE_URL`. An empty or invalid
list cannot be used for retrieval. The IQ status endpoint reports a missing
or invalid list, and the adapter denies it before token acquisition.

The adapter verifies each exact ID, name, drive and folder URL through
delegated Graph metadata before and after querying. It sends a separate KQL
`Path="exact-file-url"` filter for each approved file, adds an exact
`FileExtension` restriction when available, and rejects any returned URL that
is not that exact file. Microsoft documents that an invalid filter
can be ignored, so these restricted inputs and filters must not be weakened.
The Retrieval API returns URLs rather than immutable Graph item IDs; the
metadata checks reduce, but cannot eliminate, replacement races during a query.
Its documented API does not expose a lexical-only retrieval mode.

Fabric requires
`IQ_FABRIC_WORKSPACE_ID`, `IQ_FABRIC_AGENT_ID`, `IQ_FABRIC_TOOL_NAME`, and
`IQ_FABRIC_QUESTION_ARGUMENT` for the chosen published agent. The HMAC secret
reference points to an existing Key Vault secret; the runtime reads it with
keyless identity and never stores its value in source. Use
`IQ_FOUNDRY_ENABLED` or `IQ_WEB_ENABLED` only after the relevant owners approve
the deployment and access. Web also requires
`ALLOW_EXTERNAL_DATA_BOUNDARY=true` and `IQ_WEB_BOUNDARY_SIGNOFF=true` after
the customer data-boundary decision. A public Foundry corpus requires an
explicit decision on `FOUNDRY_IQ_REQUIRE_USER_ACL`; disabling that guard must
never be used for protected content.

Work IQ and Fabric IQ require their respective enable and boundary-signoff
flags, an interactive delegated user, tenant consent and access to the selected
data. File-read mode requests `WorkIQ.Read` only; no write or `ask` tool is
called. Microsoft marks `WorkIQ.Read` as requiring admin consent, and its
permission covers Microsoft 365 data accessible to the signed-in user; this
application further restricts reads to the approved exact paths. Preview
retrieval requests `WorkIQAgent.Ask` only after the separate
approvals above. Fabric requests `https://api.fabric.microsoft.com/.default`
and requires SDK response metadata to identify only the approved
`DataAgent.Execute.All` service scope; application-only flows are refused.
User assertions are held only in the
request or active chat worker and are never saved in checkpoints. Resuming
after a restart requires a fresh authenticated user decision. Approved
workflow steps use one of the reviewed question keys `summarize`, `key_risks`,
or `financial_metrics`; arbitrary private questions are not persisted in the
new workflow parameter.

Hosted OBO uses a managed-identity federated credential. For a trusted local
workstation, an explicitly approved `IQ_LOCAL_PUBLIC_CLIENT_ENABLED=true`
mode can instead open a native browser sign-in for the same caller. It requires
`ACCEL_PROFILE=local`, `BACKEND_HOST=127.0.0.1`,
`IQ_LOCAL_PUBLIC_CLIENT_APPROVAL_REF`, an Entra public-client localhost
redirect, and consent to the requested delegated scopes. Tokens remain in
memory. The caller's API assertion and the native app-owned ID token are
validated for the same user and tenant; approved scopes and expiry are
checked from the SDK token response. Downstream resource-owned access tokens
are treated as opaque. The backend rejects non-loopback API peers in this
mode. Azure CLI sign-in alone is never used as a substitute for another
user's delegated token. The local backend keeps an in-memory MSAL public client
for each validated tenant, user, and application. After a successful native
sign-in it attempts MSAL silent acquisition for subsequent approved scopes;
an absent account or a confirmed interaction/consent requirement can trigger
one interactive fallback in the active request. A cached bearer is usable only
with its prior validated scope metadata and signed user identity; new scope
responses are checked independently. The cache is never serialized, is limited
to 32 users, evicts one-hour-idle sessions on later use, and is cleared on backend
shutdown. Restarts and separate worker processes do not share it.
Account matching uses the `local_account_id` and `realm` fields exposed by
MSAL 1.40.0 and fails closed if they are absent or ambiguous; revalidate that
SDK contract when upgrading.

The native SDK's local browser callback waits up to
600 seconds. Its default Requests transport uses a separate 30-second
connect/read inactivity timeout and MSAL 1.40.0 configures up to one retry.
Neither timeout is a total-flow deadline: DNS resolution and a peer that keeps
delivering data can exceed them. Cancelling the awaiting task does not forcibly
interrupt the SDK worker; its receiver closes when that worker finishes. An
absolute deadline or immediate cancellation would need a different, cancellable
transport or worker architecture.

The public failure remains `delegated_exchange_unavailable`. The internal
`iq.delegation.interactive_failed` warning records only a fixed phase, category,
safe exception type or allowlisted OAuth error code, and elapsed milliseconds;
it never records SDK descriptions, callback contents, or tokens. The
`sdk_browser_timeout` category means MSAL raised its
`BrowserInteractionTimeoutError`; it does not establish why a prior sign-in
failed. Callback, browser-launch, and silent-refresh failure SDK records are
sanitized at their source loggers, including when a handler is attached
directly. This source-message contract is tested against MSAL 1.40.0 and must
be revalidated when the SDK changes.

### Delegated configuration

Use the environment's FinAgent API registration and exposed
`api://<api-app-id>/access_as_user` scope. The backend accepts its configured
API audiences, but the OBO client must be this same API application; a Graph
or other API token cannot be exchanged as the incoming assertion. If
`AUTH_ALLOWED_APP_IDS` is configured, the IQ broker enforces that allowlist
as well. Configure it for the actual caller applications in each environment;
the Azure CLI ID alone would not authorize a different hosted frontend.

FinAgent uses the following delegated permissions for the approved signed-in user:

| Resource application | Delegated scope |
|---|---|
| Work IQ | `WorkIQ.Read` |
| Microsoft Graph | `Files.Read.All` |
| Microsoft Graph | `Sites.Read.All` |
| Fabric | `DataAgent.Execute.All` |

These are delegated **Scope** entries, not application roles. Use a `Principal`
grant per approved user and resource, not `AllPrincipals` or app-only grants. Microsoft Graph's
[`oAuth2PermissionGrant`](https://learn.microsoft.com/en-us/graph/api/oauth2permissiongrant-post)
uses the signed-in user's object ID and the client/resource **service-principal
object IDs**, not their app IDs.
Future changes must preserve existing grants. `WorkIQ.Read` requires an
authorized administrator, and tenant policy may require one for the other
scopes. No `WorkIQAgent.Ask` or `Item.ReadWrite.All` is authorized.

The `http://localhost` mobile/desktop redirect is registered on that same
application; other redirects and the no-redirect public-client fallback were
preserved. The installed browser credential uses
authorization code with PKCE and an available localhost port; Entra ignores
the port when matching this redirect. Do not enable additional no-redirect
public-client flows unless separately needed and reviewed. Local public-client
mode and the private-source flags remain disabled. Once the remaining review
gates permit activation, set `IQ_OBO_CLIENT_ID` to the registration ID and
configure the local opt-in and approval reference above. The user must sign
in as the same tenant and user as the incoming API token.

Hosted OBO requires a federated credential on that registration with the
environment's Entra issuer, audience `api://AzureADTokenExchange`, and the
FinAgent managed identity's **principal/object ID** as its subject. When hosted OBO is approved for use, set
`IQ_OBO_MANAGED_IDENTITY_CLIENT_ID` to the client ID, not the principal ID.
No client secret is required. Configuration and identity assignment alone do
not prove a successful hosted exchange or private-source query.

For the direct Fabric MCP client, both local and hosted exchanges request
`https://api.fabric.microsoft.com/.default`, as specified by the
[Fabric MCP guide](https://learn.microsoft.com/en-us/fabric/data-science/data-agent-mcp-server#authentication).
The separate [Foundry delegation table](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/configure-user-delegation#use-supported-scopes)
names `https://analysis.windows.net/powerbi/api/DataAgent.Execute.All` for a
Foundry connection; the two token contracts have not been proven equivalent.
Microsoft cautions clients not to decode access tokens for APIs they do not
own. The broker instead checks expiry and scope metadata from the native SDK
response, and rejects additional service scopes or an unapproved or ambiguous
resource alias. On
2026-12-19, a native MSAL sign-in issued user-bound tokens for the approved
Work IQ, Graph and Fabric scope requests. The Graph response also named the
OIDC `email` scope and the Fabric response included the `.default` selector;
neither is an additional service permission. That token-only check preceded
the current broker change, did not retain the returned resource aliases, and
did not call any private API. Current broker interoperability, Fabric source
binding and hosted OBO are not live-verified.

The separate Microsoft 365 Copilot Retrieval API is
`POST https://graph.microsoft.com/v1.0/copilot/retrieval`; it requires
delegated `Files.Read.All` and `Sites.Read.All` for SharePoint/OneDrive.
Those permissions cover the files and sites the signed-in user can access;
the application further restricts retrieval to the approved folder.
Its read-only path is disabled by default and requires
`IQ_M365_RETRIEVAL_ENABLED`, a narrowly approved `IQ_M365_RETRIEVAL_SCOPE_URL`,
and `IQ_M365_RETRIEVAL_CONSENT_REF`; it never grants consent itself.

References: [Work IQ MCP tools](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/mcp/tool-reference),
[Work IQ retrieval](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/mcp/retrieve),
[Work IQ permissions](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/permissions),
[Fabric data agent MCP](https://learn.microsoft.com/en-us/fabric/data-science/data-agent-mcp-server),
[Foundry web search](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/web-search),
and [Foundry IQ retrieval](https://learn.microsoft.com/en-us/azure/search/agentic-retrieval-how-to-retrieve).

The approved design calls for an `iq_citations` container. If an operator
proposes co-locating citation documents in the existing `iq_retrieval_audit`
container instead, that design and retention change requires an explicit
coordinator/customer approval before configuring
`IQ_CITATION_COLOCATION_APPROVAL`. Neither setting creates a container or
grants access.

The public SEC corpus setup command creates only the named empty Search
objects. The ingestion command lands the original filing in the approved
`iq-sec-corpus` Blob container before validation and indexing:

```powershell
.\.venv-finagent-maf128\Scripts\python.exe -m app.services.sec_corpus_setup --initialize --search-endpoint $env:IQ_FOUNDRY_ENDPOINT
.\.venv-finagent-maf128\Scripts\python.exe -m app.services.sec_corpus_ingest --ingest --search-endpoint $env:IQ_FOUNDRY_ENDPOINT --blob-endpoint $env:SEC_CORPUS_BLOB_ENDPOINT
```

Run them with the backend and `accelerator_common\src` on `PYTHONPATH`. They
require an explicitly authorized Azure CLI identity and existing resource
access. A partial failure is not a successful ingestion.

## Synthetic metadata diagnostics

The optional `accelerator_common[eval]` dependency includes the Foundry
evaluation SDK. The local-only command below evaluates a user-supplied JSONL
file containing **synthetic tool and audit metadata only**, not prompts,
responses or customer data:

```powershell
$env:PYTHONPATH = (Resolve-Path .\accelerator_common\src).Path
.\.venv-finagent-maf128\Scripts\python.exe -m accelerator_common.evaluation --metadata-jsonl <observations.jsonl>
```

Each row must contain exactly `data_class` (set to `synthetic`),
`tool_events`, `expected_tools`, `expected_provider_classes`,
`allowed_outcomes`, `audit_events`, and `tool_schemas`. Referenced JSON
schemas are rejected to prevent external schema retrieval. Results are
non-gating tool-path diagnostics; they do not evaluate model quality or prove
semantic citation faithfulness. Golden dataset generation requires the
customer's D12 scoping interview and sample review, and release thresholds
require D13.
