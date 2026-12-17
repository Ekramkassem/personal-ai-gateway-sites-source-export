# Worker AgentTaskBroker ↔ GNE bridge status

Date: 2026-12-16
Branch/worktree: agenttaskbroker-integration-20261216
Status: local candidate implemented and tested; not merged or deployed.

## Files
- adapter.py — separate authenticated broker peer and local Windows owner execution principals.
- gw_call_adapter.py — Worker-shaped execute_broker_task entrypoint, strict payload/target/lease checks, result checkpoint, configurable lease extension, and checkpoint-only return mode.
- worker_bridge.py — outbound-only Worker /bridge BrokerPort, server-compatible ChatGPT principal derivation, lease_token ↔ lease_id mapping, recovery runner, DPAPI pending-store interface, at-most-once crash handling.
- test_worker_bridge.py — synthetic Worker/GNE integration and recovery tests.

## Runtime contract
- Worker route: existing authenticated POST /bridge, action=broker_rpc.
- Recovery: recoverTasks → agent_task_recover; returns summaries for ChatGPT only.
- Task creation is not sufficient: Gemini must call agent_task_dispatch after agent_task_create so the task reaches waiting_for_agent. recoverTasks intentionally excludes queued tasks.
- Broker identity is fixed to the server-derived ChatGPT peer. Caller-supplied identity fields never authorize execution.
- GNE uses a separate local Windows owner principal and only the existing remote-host-access-v8-roots.json grants.
- Only one task is processed per tick.

## At-most-once rules
1. Persist DPAPI-protected executing before calling GNE.
2. Persist exact result_request as result_ready before any D1 submission.
3. result_ready retries only submit the cached result; they never call GNE.
4. executing without a result is failed with DISPATCH_UNCERTAIN_NO_REPLAY.
5. stalled without a local receipt is claimed only to fail closed, never re-executed.
6. A dedicated cross-process single-flight lock prevents two local bridge instances from executing the same lease concurrently.

## Verification
- Broker adapter regression: 57/57.
- GNE core regression: 80/80.
- GNE MCP stdio smoke: 1/1.
- GNE FastMCP adapter smoke: 1/1.
- Worker bridge tests include successful execution, principal/lease mapping, result_ready recovery, lost submit response, lease expiry, stalled no-replay, and one-task-per-tick.
- See Gemini Connector SDD ledger for the complete cross-repository regression counts.

## Release boundary
This is a candidate branch only. No Worker/Site publish, D1 migration, root-grant change, Gemini MCP URL/credential change, or live bridge enablement occurred. The Gemini Connector Windows bridge is configured to keep AgentTaskBroker disabled by default. Actual Cloudflare D1 and Gemini Desktop end-to-end verification require the supported Sites publish workflow and the existing DPAPI bridge configuration.
