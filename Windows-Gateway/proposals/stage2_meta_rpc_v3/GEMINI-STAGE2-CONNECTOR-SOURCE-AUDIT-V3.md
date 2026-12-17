# Personal AI Gateway — Corrected Gemini Connector Source Audit (v3)

**Date:** 2026-12-16  
**Supersedes (without overwriting):** Sealed v2 `GEMINI-STAGE2-CONNECTOR-SOURCE-AUDIT-V2.md`  
**Audit Root:** `C:\Users\YOSIF\Documents\Codex\2026-12-14\create-a-new-site-with-sites\gemini-connector\`

---

## 1. Correction Notice (D1 Migrations `0000`–`0002` Verified Present)

In sealed v2, `gateway_host_file_list` did not traverse the hidden dot-directory `dist/.openai/drizzle/`, causing the v2 audit to report D1 migrations `0000`–`0002` as absent. Direct read-only inspection of `dist/.openai/drizzle/` confirms **all three D1 migrations and the Drizzle journal exist intact**:

| File (relative to `gemini-connector/`) | Exact Size (bytes) | Verified SHA-256 | Coverage |
|---|---:|---|---|
| `dist/.openai/drizzle/0000_provider.sql` | `439` | `74728dbc47745a6e1c4d155a178a07026c1a4c0984ed5fc5d440b402b0fb6bef` | **100% Complete** |
| `dist/.openai/drizzle/0001_owner_queue.sql` | `115` | `757027e0f715a0e66d22c5b3ce3f56ad1637e6281fb0a22171cb00da300dd894` | **100% Complete** |
| `dist/.openai/drizzle/0002_gateway_calls.sql` | `754` | `e813a05c9551475880108efb06462e8c78b2bf9b4cda0d092a86b56cb3edded5` | **100% Complete** |
| `dist/.openai/drizzle/meta/_journal.json` | `479` | `78763a4ecd4f4f1a30fa90996b4e28f505336e8a4c35df181f8e1b4a91bd7236` | **100% Complete** |
| `dist/server/index.js` | `16,327` | `51376f3b9ebd291811b0435e665f903c0b7918dd8d230c0df976b0e9eef9089c` | **100% Complete** |
| `dist/server/gateway-bridge.mjs` | `13,423` | `62ce2c460472443b103fadc03545beb2ee90b366773a0d74e82e07cb84abd5f3` | **100% Complete** |
| `dist/server/gateway-tools.mjs` | `30,667` | `081c9b742ef1f02fdbb8b136c6fe13f1baf31b1c8d11e4c4b2f860d3ef5a0211` | **100% Complete** |
| `windows_provider_bridge.py` | `14,967` | `56d8fa7f2cc5441bccbd32c9c30484e64daa1bf653fd16055ce93125ffb44cb5` | **100% Complete** |
| `provider_queue.py` | `2,126` | `7b26f55b0740aa47889ff8ad524b003a7762d457411dc10865a837dece5706e8` | **100% Complete** |

---

## 2. Verified D1 Schema from `dist/.openai/drizzle/0000`–`0002`

- **`0000_provider.sql` (`idx: 0`, `tag: "0000_provider"`):**
  - `tasks (task_id TEXT PRIMARY KEY, capability_hash TEXT UNIQUE, request_hash TEXT NOT NULL, request_json TEXT NOT NULL, inputs_json TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, response_json TEXT, created TEXT NOT NULL)`
  - `outputs (task_id TEXT NOT NULL, path TEXT NOT NULL COLLATE NOCASE, text TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, PRIMARY KEY(task_id,path))`
- **`0001_owner_queue.sql` (`idx: 1`, `tag: "0001_owner_queue"`):**
  - `owner_queue (slot INTEGER PRIMARY KEY CHECK(slot=1), queue_hash TEXT NOT NULL UNIQUE, task_id TEXT)`
- **`0002_gateway_calls.sql` (`idx: 2`, `tag: "0002_gateway_calls"`):**
  - `gateway_calls (call_id TEXT PRIMARY KEY, queue_hash TEXT NOT NULL, request_id TEXT NOT NULL, operation TEXT NOT NULL, mutating INTEGER NOT NULL CHECK (mutating IN (0,1)), args_json TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('queued','leased','completed','cancelled','expired','unknown')), result_json TEXT, lease TEXT, lease_until INTEGER, expires INTEGER NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL, UNIQUE(queue_hash, request_id))`
  - `CREATE INDEX IF NOT EXISTS gateway_calls_dispatch ON gateway_calls(queue_hash, status, lease_until, created)`
  - `gateway_bridge_state (id INTEGER PRIMARY KEY CHECK (id = 1), last_seen INTEGER NOT NULL)`
- **`meta/_journal.json`:** Drizzle SQLite journal version `7`, dialect `"sqlite"`, 3 entries (`idx 0..2`, `version: "6"`). Any future additive `0003_agent_task_broker.sql` migration (only after explicit owner approval) must be registered as `idx: 3` in this journal.

---

## 3. Verified Special-Tool Routing & Key Constraints (`gateway-bridge.mjs`)

- **`gateway_calls.request_id` (`gateway-bridge.mjs:4`):** Strictly `^[A-Za-z0-9_-]{1,64}$` with `UNIQUE(queue_hash, request_id)`. Distinct from Stage-2 broker `idempotency_key` (`^[A-Za-z0-9._:-]{1,128}$`).
- **Special Synchronous Tools (`gateway-bridge.mjs:21, 79-93`):**
  - `gateway_device_status`: synchronous D1 read of `gateway_bridge_state(id=1)`; rejects **any** argument (`if (Object.keys(args).length) return bad("No arguments expected")`). Must **never** receive an injected `request_id`.
  - `gateway_remote_ping`: synchronous echo expecting exact `{ challenge }` (`Object.keys(args).length === 1`). Must **never** receive an injected `request_id`.
  - `gateway_job_status`: synchronous D1 read of `gateway_calls` expecting exact `{ job_id }`. Must **never** receive an injected `request_id`.
