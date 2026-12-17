# Personal AI Gateway ? Windows runtime

## Current MCP entrypoint
- gateway_v13.py ? local Gateway V13 MCP server (97 tools in the release-candidate smoke test).
- The remote ChatGPT Gateway Site is a separate Worker source package; it is exported under Gateway-Site/ in the GitHub repository.

## Cloudflare Gateway transition readiness

- `remote_probe_agent_v8_gemini_candidate.py` supports `GATEWAY_REMOTE_PROBE_BASE` with a strict allowlist: the current ChatGPT Site endpoint (default) or the new Cloudflare `/api/v1` endpoint.
- The default remains the existing ChatGPT Site URL; the running service has not been switched or restarted.
- Requests use `User-Agent: Personal-AI-Gateway/8.0` so Cloudflare accepts the Windows Python client. The old `OAI-Sites-Authorization` bearer is sent only to the legacy ChatGPT Site; Cloudflare receives only the existing DPAPI device key.
- On 2026-12-17, the actual Windows agent module loaded the DPAPI credential and successfully completed `register` and `heartbeat` against the new Cloudflare Worker (HTTP 200 for both). No raw key was printed.

## GNE and AgentTaskBroker
- gne/ ? 19 local execution tools and FastMCP adapter.
- broker_gne_adapter/ ? policy-checked adapter, Worker Bridge, task recovery, and tests.
- Do not expose GNE tools directly to peer MCP clients; peer execution must pass through the broker and policy adapter.

## Tests
Use the Python runtime configured for the Gateway host. Focused suites:
- python -m unittest discover -s broker_gne_adapter -p 'test_*.py' -v
- python -m unittest discover -s gne -p 'test_*.py' -v
- python -m unittest gne_fastmcp_adapter_smoke_test -v

See RELEASE-CANDIDATE-STATUS-20261217.md for the exact release status and known verification limits.
