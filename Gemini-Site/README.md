# Gemini Connector — Cloudflare source export

## Cloudflare account and D1 target
- Account ID: `756836693310cf60123fea7f81b5cc16`.
- Worker name: `gemini-task-connector`.
- Workers subdomain: `sharmayoussef.workers.dev`.
- D1 database name: `gemini-task-connector`.
- D1 database ID: `4386a898-12da-458e-b8f8-6cb989e804f9`.
- Dashboard inspection confirmed the database was newly created and empty; GitHub Actions run 50049513668 subsequently applied all five remote D1 migrations successfully on 2026-12-17.

## Worker entrypoint and runtime
- Wrangler config: `wrangler.jsonc`.
- Entrypoint: `worker.mjs`, a default-only wrapper of `dist/server/index.js` that preserves the original named exports for tests without exposing them as Worker entrypoints.
- All relative Worker imports are included.
- No build step or external npm runtime dependency is required.
- D1 binding: `DB`.
- Worker secret: `BRIDGE_KEY`.
- `nodejs_compat` is explicitly enabled.

## D1 migration chain
The complete fresh-database migration chain is included:
- `dist/.openai/drizzle/0000_provider.sql` — SHA-256 `65d002ac0f419a99c425d3a2441f7cefbe5da3389717d3b6a2f28f99a5e50c91`.
- `dist/.openai/drizzle/0001_owner_queue.sql` — SHA-256 `177e32723a54c368cd5b025e649cc89b7c89bb7eda645d4dc3a19ade2b8ce2cf`.
- `dist/.openai/drizzle/0002_gateway_calls.sql` — SHA-256 `e813a05c9551475880108efb06462e8c78b2bf9b4cda0d092a86b56cb3edded5`.
- `dist/.openai/drizzle/0003_agent_task_broker.sql` — SHA-256 `22579539d352ec726330017b2ecfdb626638aadd981ad76fc19cf3fe5e6eef2a`.
- `dist/.openai/drizzle/0004_agent_task_broker_backfill.sql` — SHA-256 `a33ea63732260a217a96a1e25a6ca476cee3e3ceba7326ee0434f09f855fc942`.
- `dist/.openai/drizzle/meta/_journal.json` — SHA-256 `fcd63f4967132511e20b3fe3cf8e82a7b3e3ff9498f996de704aebbf398e3ed6`.

The migration directory is configured in `wrangler.jsonc`. Cloudflare D1 supports the configured `migrations_dir` field and Wrangler applies pending migrations in numeric order.

Historical local validation:
- Isolated local Miniflare D1 verification (2026-12-16): migrations 0000–0004 applied 5/5; Connector D1 + Worker v3 Node tests passed 68/68.
- AgentTaskBroker in-memory integration fixture: 1/1 passed.
- The uploaded base migrations were also independently applied to an in-memory SQLite database.
These are local tests, not production D1 verification.

## GitHub Actions setup
Add these GitHub repository Actions secrets under Settings → Secrets and variables → Actions:

1. `CLOUDFLARE_API_TOKEN` — account-scoped Cloudflare API token with:
   - Account: `Account Settings Read`
   - Account: `Workers Scripts Write`
   - Account: `D1 Write`
2. `BRIDGE_KEY` — the **existing shared bridge key** used by the currently connected Windows Provider Bridge. Do not generate a replacement for this migration and do not commit or paste the value into source code.

The account ID and D1 database ID are already stored in `wrangler.jsonc`; no separate `CLOUDFLARE_ACCOUNT_ID` GitHub secret is needed.

## Controlled operations
- `.github/workflows/migrate-gemini-d1.yml`: manual-only. Requires selecting `APPLY_MIGRATIONS`; it first lists pending remote migrations, then applies them to the configured new D1 database.
- `.github/workflows/deploy-gemini-worker.yml`: manual-only. Requires entering `DEPLOY`; it checks the required secrets without printing them, performs a dry-run bundle check, then deploys the Worker and installs `BRIDGE_KEY` from GitHub Actions Secrets.

Do not run the migration workflow against any database other than the newly created empty `gemini-task-connector` database. The migration workflow does not export or import production data. The existing ChatGPT Sites database and its owner-queue capability/data remain separate and unchanged.

## Current boundary
- All five Cloudflare D1 migrations were applied successfully in run 50049513668. No historical task/queue data has been imported.
- No Cloudflare Worker has been deployed yet.
- No Worker secret has been configured yet.
- No production Site, Windows DPAPI state, or existing Gemini connection has been changed.
- This repository contains the Gemini Connector source export, not the separate complete Gateway Site source.
