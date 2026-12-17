# Personal AI Gateway ? Windows runtime

## Current MCP entrypoint
- gateway_v13.py ? local Gateway V13 MCP server (97 tools in the release-candidate smoke test).
- The remote ChatGPT Gateway Site is a separate Worker source package; it is exported under Gateway-Site/ in the GitHub repository.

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
