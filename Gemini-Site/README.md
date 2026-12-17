# Gemini Connector — source export

Latest locally inspected Gemini Connector Worker candidate, including Meta-RPC v3 and AgentTaskBroker modules.

- Source inspected on 2026-12-17.
- Worker entrypoint asserts the legacy 86-tool surface before the facade adds five Meta-RPC tools.
- AgentTaskBroker remains disabled in the local DPAPI configuration.
- The complete D1 migration chain for a fresh database is now included:
  - `dist/.openai/drizzle/0000_provider.sql` — 438 bytes; SHA-256 `65d002ac0f419a99c425d3a2441f7cefbe5da3389717d3b6a2f28f99a5e50c91`.
  - `dist/.openai/drizzle/0001_owner_queue.sql` — 114 bytes; SHA-256 `177e32723a54c368cd5b025e649cc89b7c89bb7eda645d4dc3a19ade2b8ce2cf`.
  - `dist/.openai/drizzle/0002_gateway_calls.sql` — 754 bytes; SHA-256 `e813a05c9551475880108efb06462e8c78b2bf9b4cda0d092a86b56cb3edded5`.
  - `dist/.openai/drizzle/0003_agent_task_broker.sql` — 4,196 bytes; SHA-256 `22579539d352ec726330017b2ecfdb626638aadd981ad76fc19cf3fe5e6eef2a`.
  - `dist/.openai/drizzle/0004_agent_task_broker_backfill.sql` — 2,507 bytes; SHA-256 `a33ea63732260a217a96a1e25a6ca476cee3e3ceba7326ee0434f09f855fc942`.
  - `dist/.openai/drizzle/meta/_journal.json` — 1,475 bytes; SHA-256 `fcd63f4967132511e20b3fe3cf8e82a7b3e3ff9498f996de704aebbf398e3ed6`.
- The integration fixture `tests/edge_broker_d1/meta_rpc_d1_worker_integration.test.mjs` applies the AgentTaskBroker migrations to an in-memory SQLite database. Latest narrow run: 1/1 passed, exit code 0.
- Historical isolated local Miniflare D1 verification (2026-12-16): migrations 0000–0004 applied 5/5; Connector D1 + Worker v3 Node tests passed 68/68. No remote D1 command was used.
- **Cloudflare deployment configuration is still incomplete:** no `wrangler.jsonc`/`wrangler.toml` or `package.json` is included. The Worker entrypoint can be used directly as `dist/server/index.js`; configure D1 binding `DB`, its Cloudflare database ID, `migrations_dir = "dist/.openai/drizzle"`, compatibility date, and `nodejs_compat`. Configure secret `BRIDGE_KEY` separately. A package manifest/lockfile is optional for a direct Wrangler deploy, but useful for pinned tooling.
- **Production boundary:** no migration has been applied to the Sites-managed production D1 database. No new Cloudflare Worker or ChatGPT Site version has been published, and the existing Gemini connection and production Site remain unchanged.
- No secrets, bridge credentials, or DPAPI state are included.

This is a source handoff only, not a production deployment.
