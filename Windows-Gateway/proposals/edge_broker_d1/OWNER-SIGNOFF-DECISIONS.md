# Schema Decisions Requiring Owner Signoff

1. **`max_hops` Ceiling (`8` vs `16`):**
   - `0003_agent_task_broker.sql` allows `max_hops <= 16` (matching `CONTRACT.schema.json`), while `broker-reference.mjs` hard-caps `HARD_MAX_HOPS = 8`. Owner must confirm the production ceiling (`8` recommended).
2. **`authenticated_principal` Canonical Form:**
   - `0003_agent_task_broker.sql` stores `authenticated_principal_json` (matching `CONTRACT.schema.json` object `{ principal_id, agent_id, role, auth_method }`), whereas `broker-reference.test.mjs` used a bare string. Owner must confirm the canonical object shape.
3. **`cleanup_receipts` Retention & Outbox Ack:**
   - `agent_task_cleanups` records pending/completed cleanup outbox rows per `task_id`. Owner must confirm whether `windows_provider_bridge.py` acknowledges cleanup receipts via `/bridge` or if D1 TTL pruning is required.
