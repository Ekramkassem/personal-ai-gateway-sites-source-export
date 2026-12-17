# Gemini Connector — source export

Latest locally inspected Gemini Connector Worker candidate, including Meta-RPC v3 and AgentTaskBroker modules.

## Worker entrypoint and runtime
- Wrangler entrypoint: `dist/server/index.js`.
- All relative Worker imports are included in this repository.
- No build step or external runtime npm dependency is required.
- Runtime bindings referenced by the entrypoint: D1 binding `DB` and secret `BRIDGE_KEY`.
- `node:crypto` is imported by the Edge Broker module. The Wrangler config uses compatibility date `2026-12-17`; Cloudflare enables Node.js compatibility by default for dates on or after `2026-08-04`.
- Wrangler config: `wrangler.jsonc`. Its `database_id` is intentionally a placeholder until the target Cloudflare D1 database is created or selected.

## D1 migration chain
The complete fresh-database migration chain is included:
- `dist/.openai/drizzle/0000_provider.sql` — 438 bytes; SHA-256 `65d002ac0f419a99c425d3a2441f7cefbe5da3389717d3b6a2f28f99a5e50c91`.
- `dist/.openai/drizzle/0001_owner_queue.sql` — 114 bytes; SHA-256 `177e32723a54c368cd5b025e649cc89b7c89bb7eda645d4dc3a19ade2b8ce2cf`.
- `dist/.openai/drizzle/0002_gateway_calls.sql` — 754 bytes; SHA-256 `e813a05c9551475880108efb06462e8c78b2bf9b4cda0d092a86b56cb3edded5`.
- `dist/.openai/drizzle/0003_agent_task_broker.sql` — 4,196 bytes; SHA-256 `22579539d352ec726330017b2ecfdb626638aadd981ad76fc19cf3fe5e6eef2a`.
- `dist/.openai/drizzle/0004_agent_task_broker_backfill.sql` — 2,507 bytes; SHA-256 `a33ea63732260a217a96a1e25a6ca476cee3e3ceba7326ee0434f09f855fc942`.
- `dist/.openai/drizzle/meta/_journal.json` — 1,475 bytes; SHA-256 `fcd63f4967132511e20b3fe3cf8e82a7b3e3ff9498f996de704aebbf398e3ed6`.

The uploaded base migrations 0000–0002 were independently applied in an in-memory SQLite database in this handoff session; they created the expected five base tables and the gateway dispatch index. Historical isolated local Miniflare D1 verification (2026-12-16): migrations 0000–0004 applied 5/5; Connector D1 + Worker v3 Node tests passed 68/68. The narrow AgentTaskBroker integration fixture also passed 1/1. These are local test results, not production database verification.

## Manual GitHub Actions deployment
The workflow `.github/workflows/deploy-gemini-worker.yml` is manual-only. It deploys only when someone explicitly runs it from GitHub Actions and enters `DEPLOY`.
Before using it:
1. Set GitHub repository Actions secrets `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`.
2. Create/select the target D1 database and replace the placeholder `database_id` in `wrangler.jsonc`.
3. Configure Worker secret `BRIDGE_KEY` directly in Cloudflare. Do not commit its value or put it in workflow logs.
4. Confirm how the existing ChatGPT Sites D1 data and owner-queue identity will be preserved/re-established. The source bundle contains schema migrations, not a production data export.
5. Confirm the target database schema/migration history before running any remote migration command.

The workflow does not apply D1 migrations or set Worker secrets; it only deploys the Worker. Typical Wrangler commands after the database is configured:
```powershell
npx wrangler d1 migrations list gemini-task-connector --remote
npx wrangler d1 migrations apply gemini-task-connector --remote
npx wrangler secret put BRIDGE_KEY
npx wrangler deploy
```

Do not run migrations against a database containing existing data until its current schema and migration history have been inspected. No Cloudflare database has been created, no production data imported, no secret configured, and no Worker deployed by this export.

## Important limitations
- This repository currently contains the Gemini Connector source export, not a complete export of the separate Gateway Site.
- The Wrangler config remains a template until a real D1 database ID is supplied.
- AgentTaskBroker remains disabled in the local DPAPI configuration.
- No secrets, bridge credentials, or DPAPI state are included.
- The currently deployed ChatGPT Site remains unchanged.
