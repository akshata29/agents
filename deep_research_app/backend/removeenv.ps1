# Clears the process-level settings a local Deep Research session may have exported. Nothing here is a
# credential: the backend is keyless (Entra tokens only), so there is no API key to remove.
$names = @(
    "AZURE_AI_PROJECT_ENDPOINT",
    "APIM_GATEWAY_URL",
    "APIM_AUDIENCE_SCOPE",
    "AZURE_TENANT_ID",
    "COSMOSDB_ENDPOINT",
    "DEEP_RESEARCH_STATE_DATABASE",
    "DEEP_RESEARCH_STATE_CONTAINER",
    "DEEP_RESEARCH_ACCESS_TOKEN"
)
foreach ($name in $names) {
    Remove-Item "Env:$name" -ErrorAction SilentlyContinue
}
