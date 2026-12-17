# Gemini Connector — source export

Latest locally inspected Gemini Connector Worker candidate, including Meta-RPC v3 and AgentTaskBroker modules.

- Source inspected on 2026-12-17.
- Worker entrypoint asserts the legacy 86-tool surface before the facade adds five Meta-RPC tools.
- AgentTaskBroker remains disabled in the local DPAPI configuration.
- The original additive D1 migrations have been recovered from the authoritative local Worker checkout and are included below:
  - `dist/.openai/drizzle/0003_agent_task_broker.sql` — 4,196 bytes; SHA-256 `22579539d352ec726330017b2ecfdb626638aadd981ad76fc19cf3fe5e6eef2a`.
  - `dist/.openai/drizzle/0004_agent_task_broker_backfill.sql` — 2,507 bytes; SHA-256 `a33ea63732260a217a96a1e25a6ca476cee3e3ceba7326ee0434f09f855fc942`.
  - `dist/.openai/drizzle/meta/_journal.json` — 1,475 bytes; SHA-256 `fcd63f4967132511e20b3fe3cf8e82a7b3e3ff9498f996de704aebbf398e3ed6`.
- The integration fixture `tests/edge_broker_d1/meta_rpc_d1_worker_integration.test.mjs` applies both migrations to an in-memory SQLite database. Latest narrow run: 1/1 passed, exit code 0.
- Historical isolated local Miniflare D1 verification (2026-12-16): migrations 0000–0004 applied 5/5; Connector D1 + Worker v3 Node tests passed 68/68. No remote D1 command was used.
- This export includes the AgentTaskBroker delta migrations 0003/0004 and the journal; it is not a standalone fresh-database bootstrap bundle containing migrations 0000–0002.
- **Production boundary:** migrations 0003/0004 have not been applied to the Sites-managed production D1 database. No new Site version has been published, and the existing Gemini connection and production Site remain unchanged.
- No secrets, bridge credentials, or DPAPI state are included.

This is a source handoff only, not a production deployment.
