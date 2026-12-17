# Gemini Connector — source export

Latest locally inspected Gemini Connector Worker candidate, including Meta-RPC v3 and AgentTaskBroker modules.

- Source inspected on 2026-12-17.
- Worker entrypoint asserts the legacy 86-tool surface before the facade adds five Meta-RPC tools.
- AgentTaskBroker remains disabled locally.
- The inspected source directory did not contain migrations 0003_agent_task_broker.sql or 0004_agent_task_broker_backfill.sql, nor a Drizzle migration journal. Retrieve these from the authoritative migration source before Site deployment; do not recreate them by assumption.
- No secrets or DPAPI state are included.

This is a source handoff only: no Site publish, D1 migration, or runtime MCP tool-count verification was performed.
