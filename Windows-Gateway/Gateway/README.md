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


## Universal Instant Coding Engine (additive, in development)

- `universal_coding_engine.py` provides project-agnostic project discovery, adaptive task classification, deterministic workflow skeletons, and durable session receipts.
- `universal_coding_engine_mcp.py` exposes six additive MCP operations: project discovery, task classification, plan building, session creation, session status, and receipt recording. Gateway V13 registers these tools without changing existing tool implementations.
- It is intentionally model-neutral: it does not select, invoke, or route any model. GPT-6.2 Instant remains the user's chosen reasoning model in ChatGPT.
- Execution is delegated to existing Gateway V13 / GNE capabilities; this first increment does not add a second execution daemon or alter MCP endpoints.
- Project discovery is bounded and read-only. It skips common generated/dependency folders and inventories source paths/manifests/test candidates without reading file contents.
- Session checkpoints are stored separately under `Memory/UniversalCoding/sessions.sqlite3`.
- Windows CI validates compilation and focused unit tests.
- This branch is isolated; no production deployment, MCP registration, existing feature replacement, or database migration is included yet.

The intended workflow is: discover project -> classify task -> build context -> plan -> execute through existing GNE/workspace tools -> verify -> persist receipts. Task-specific plans and acceptance criteria remain owned by the active reasoning model; the engine supplies bounded state and execution infrastructure.
