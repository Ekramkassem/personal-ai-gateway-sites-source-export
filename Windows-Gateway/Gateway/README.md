# Personal AI Gateway ? Windows runtime

## Current MCP entrypoint
- gateway_v13.py ? local Gateway V13 MCP server (97 tools in the release-candidate smoke test).
- The remote ChatGPT Gateway Site is a separate Worker source package; it is exported under Gateway-Site/ in the GitHub repository.

## Cloudflare Gateway transition readiness

- `remote_probe_agent_v8_gemini_candidate.py` supports `GATEWAY_REMOTE_PROBE_BASE` with a strict allowlist: the current ChatGPT Site endpoint (default) or the new Cloudflare `/api/v1` endpoint.
- The code default remains the existing ChatGPT Site URL for rollback. The active scheduled task now has the persistent user override set to the Cloudflare `/api/v1` endpoint.
- Requests use `User-Agent: Personal-AI-Gateway/8.0` so Cloudflare accepts the Windows Python client. The old `OAI-Sites-Authorization` bearer is sent only to the legacy ChatGPT Site; Cloudflare receives only the existing DPAPI device key.
- On 2026-12-17, the scheduled task `AI Workspace Gateway Remote Probe` was restarted with the persistent user override. Its live `state.json` reports `state=online` and `gateway_api_base=https://personal-ai-gateway.sharmayoussef.workers.dev/api/v1`. The same DPAPI key is used; no raw key was printed. The old ChatGPT Site remains available as rollback, and old queued jobs were not migrated.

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
