# Yahoo Finance MCP

FinAgent uses the installed MCP 2.x `MCPServer` with Streamable HTTP at
`http://127.0.0.1:8001/mcp`. Requests require the `X-API-Key` header. The
server binds to loopback and refuses to start without `MCP_API_KEY`.

For local development run `pwsh .\dev.ps1` from `finagent_dynamic_app`.
The launcher generates an ephemeral credential, starts this server, and checks
authenticated MCP initialization and tool discovery before starting the other
services. Do not copy the generated credential to a file or share it.

To run the server independently, set a private `MCP_API_KEY` in the process
environment and run `python -m mcp_servers.main` from `backend`. Configure
the same key and `YAHOO_FINANCE_MCP_URL` in the backend process. The unauthenticated
`/health` endpoint indicates whether the local service is configured; it does
not verify Yahoo's availability or data quality.

Tools include stock information, price history, company news, financial
statements, option data and analyst recommendations. A successful MCP readiness
check does not guarantee an upstream Yahoo request will succeed. Provider errors
are surfaced as unavailable rather than replaced with synthetic data.
