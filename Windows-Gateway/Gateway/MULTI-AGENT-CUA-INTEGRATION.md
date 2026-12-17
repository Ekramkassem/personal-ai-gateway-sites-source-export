# Multi-Agent Desktop CUA Integration

Status: architecture captured; source migration into this worktree is pending.
Source record: `Gateway_ChatGPT_Gemini_CUA_Conversation_Record.pdf` (16 Dec 2026).
This document distinguishes historical reported milestones from checks performed against the current local source.

## 1. Two separate ChatGPT/Gemini connection paths

### Second ChatGPT account
- The second ChatGPT account was connected through a private cloned Site/plugin, not through a second Windows Agent or a new backend.
- Historical reported state: Original Gateway Version 12; Clone Version 4.
- Plugin ID: `plugin_asdk_app_sites_c68a7b3a46148191b2a1fa574b8b56f0`.
- The clone's upstream route was `/clone/mcp`; the original `/mcp` route was reported unchanged and continued to reject unauthenticated requests.
- A capabilities job on `yosif-pc` was reported completed: `91cdeaed-40e1-4bdf-affe-5cf2875ec9fb`.
- These are historical conversation claims, not a fresh production-route certification. Do not change either route, Site visibility, credentials, D1, queue, or Windows Agent as part of this integration.

### Gemini
- Gemini uses its dedicated MCP Connector and permanent queue-capability URL.
- Its documented execution path is Gemini Desktop -> Gemini Connector MCP -> D1 queue -> Windows provider bridge -> existing Gateway dispatcher -> Windows PC.
- This queue-based connector is distinct from the ChatGPT cloned-Site reverse proxy. Do not conflate their authentication or dispatch contracts.

## 2. Canonical desktop input protocol

All prompts are prepared in the clipboard. Use the already identified exact application window; do not rediscover it on every routine dispatch while its HWND/PID/process-creation identity remains valid.

- ChatGPT Desktop: activate `ChatGPT.exe` -> `Ctrl+V` -> `Enter`.
- Gemini Desktop: activate `Gemini.exe` -> `Shift+Esc` -> `Ctrl+V` -> `Enter`.

The two applications share one Windows keyboard, clipboard and foreground desktop. Independent jobs may be enqueued promptly, but focus/clipboard/input sequences MUST be serialized. Never send keystrokes to both windows concurrently.

Report three distinct milestones:
1. **Dispatched:** the Gateway accepted and started the desktop job.
2. **UI verified:** the CUA worker completed its post-input identity/focus check and emitted `post_input_verified`.
3. **Model response verified:** the target application actually returned the expected response. A successful queue receipt or UI input receipt alone is not a model response.

## 3. Existing source observed in the main checkout

These files currently exist in `C:\Users\YOSIF\Documents\AI-Workspace\Gateway\`, outside this clean integration worktree:

- `cua_desktop_adapter.py`
- `approved_desktop.py`
- `desktop_actions.py`
- `remote_desktop_jobs_candidate.py`
- `execution_queue.py`
- `test_cua_chatgpt_dispatch_order.py`
- `test_cua_gemini_dispatch_order.py`
- `Gemini-Gateway-AutoTrigger.ps1`

Current local SHA-256 values observed:
- `cua_desktop_adapter.py`: `c43d289ff29f94aa003ae8e88b645c47f580dd4b493ca36c5056b641edd644e0`
- `approved_desktop.py`: `a5ec79433e167272f66b9c19490780372bfaf28b9c8cc5db8109d16edf4ee428`
- `desktop_actions.py`: `705cc38c0a8511a71db38b9824e960bc0ffec7a1340ed8d02ff942c1982c7584`
- `remote_desktop_jobs_candidate.py`: `595ea73eadc885b0be86729a3b28b48ddff9e9a5a599b5d7ada3fe7b5abc3b13`
- `execution_queue.py`: `71d2ec095746aa83a63b827b18954c7e778481a3019fe0e1d1a34b2c5963d56b`
- `test_cua_chatgpt_dispatch_order.py`: `0347eaf96e8bc45080287064148871f68e7f8e71caa04fa70a9b42052259d636`
- `test_cua_gemini_dispatch_order.py`: `9db281576cf32de262d425a1f6f0b5be6ae3cb62a53d59bcf7719f5ef0ca94a7`

The owner manifest at `Logs/desktop-owner-v1.json` contains matching SHA-256 pins for the worker, adapter, policy and runtime files. A dated backup of that manifest exists. Preserve the manifest/pin validation; do not bypass it.

## 4. Dispatch serialization and monitor responsibilities

- `remote_desktop_jobs_candidate.dispatch()` reserves the shared `desktop` and `heavy-work` resources and enters `local_tasks.worker_lock()` before launching `approved_desktop.py`.
- `execution_queue.drain()` uses an exclusive worker lock around claim/dispatch processing.
- `approved_desktop.py` uses Cua Driver as the primary desktop input path and independently checks exact HWND, PID and process creation time.
- The CUA adapter validates the target again before input, prevents duplicate prompt/paste/Enter within a session, and verifies foreground identity before Enter.
- `Gemini-Gateway-AutoTrigger.ps1` is monitor-only. It validates staged task/response identity and maintains a single-flight active task; it is not a second keyboard sender.

## 5. Verification performed for this integration record

On the current main checkout, using MotherDuck Python 3.14.10, the focused unit tests were executed:

```powershell
python -m unittest -v test_cua_chatgpt_dispatch_order test_cua_gemini_dispatch_order
```

Result: **8/8 passed**. These are mocked dispatch-order/duplicate-prevention tests, not a live two-app model round-trip test.

The conversation record reports ChatGPT and Gemini readiness replies and a parallel enqueue test. The PDF itself cautions that some underlying tool traces were hidden/redacted; treat those as historical reported results until a fresh live test captures both application replies.

The current integration worktree does not yet contain the CUA source files listed above. The main checkout is heavily modified/untracked, so migrate only the exact pinned CUA files into a dedicated integration branch/worktree after checking each manifest hash. Do not copy the entire dirty main checkout.

## 6. Important identity distinction

The PDF establishes the second ChatGPT account's cloned-Site plugin connection and separately records CUA tests against a window named `ChatGPT.exe`. It does not prove that the desktop window was logged into that same second account. Verify the desktop account/session before claiming those two identities are the same.

## 7. Integration order

1. Preserve the current Gemini MCP URL/connection, credentials, D1, queue, Site visibility and existing Windows Agent.
2. Reconcile the current GNE core/stdio worktree with the latest `broker_gne_adapter` worktree before changing their code.
3. Migrate the exact CUA files and their matching owner-manifest pins into a dedicated integration worktree; retain the original main checkout and rollback copies.
4. Run the 8 focused CUA tests and existing Gateway desktop-worker tests under the actual configured runtime.
5. Run one controlled live ChatGPT Desktop task and one Gemini Desktop task. Enqueue both independently, confirm serialized UI execution, and capture the actual model replies separately from dispatch/UI receipts.
6. Only then connect the CUA/desktop job path to the shared multi-agent task broker. Do not deploy or change production routes as part of these steps.

No production deployment, endpoint change, credential change, D1 migration or queue mutation is authorized by this document.

## CUA source migration completed

The latest owner-pinned Windows CUA/Gateway V8 desktop path has now been copied into this integration worktree. Its exact source hashes and backups are recorded in CUA-SOURCE-MIGRATION-20261216.json. The CUA driver executable is present and a read-only inventory found the Gemini desktop window.

The two dispatch-order test modules pass 8/8. The complete AgentTaskBroker Worker proposal tests pass 74/74, GNE core passes 76/76, and the GNE broker adapter passes 45 with one Windows symlink-privilege skip. Both MCP smoke tests pass. This proves local source integration and regression compatibility; it does not yet prove a real Gemini response through the new D1 Worker route.

The only remaining release gate is a live Gemini task through the AgentTaskBroker Worker after publishing the candidate to the existing Connector Site. No current Site, D1, Gemini URL, credentials, or live Gateway configuration has been changed.
