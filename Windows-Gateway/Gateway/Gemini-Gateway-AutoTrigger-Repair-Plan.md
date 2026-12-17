# Gemini Gateway AutoTrigger Single-Flight Repair Plan

**Goal:** Prevent a new Gemini trigger from interrupting an active response and only release the queue slot after the matching task response is durably submitted.

**Architecture:** Keep the existing lightweight PowerShell watcher and local queue-intents directory. Add a persisted active-task state, validate `response.json` against the task ID and request hash, and send `GATEWAY_EXECUTE` plus Enter in one `SendKeys` call after confirming Gemini is foreground.

**Tech Stack:** Windows PowerShell 5.1, WScript.Shell, local Gemini Task Connector exchange files. No new dependencies.

**Spec:** User-approved single-flight behavior in the conversation on 2026-12-15.

## Global Constraints
- Never click or invoke “Answer now”.
- Never send another `GATEWAY_EXECUTE` while an active task has no matching response.
- Preserve the existing processed task IDs and migrate state v1 to v2 without replaying historical tasks.
- Treat `response.json` as completion only when schema, task ID, and request SHA-256 all match.
- If dispatch outcome is uncertain, keep the active lock; do not automatically retry and risk interrupting Gemini.
- Do not change Gateway V8, Gemini Connector, or unrelated files.

## Review Focus
- Watcher restart while a task is active: active lock must survive restart.
- Malformed or mismatched response: must not release the active slot.
- Two queued tasks: second must not trigger before first response is verified.
- Gemini not found or not foreground: do not type into another application.
- Enter delivery: command and Enter must be sent together, not as separate calls.

## Task 1: Single-flight watcher and regression test

**Files**
- Modify: `Gemini-Gateway-AutoTrigger.ps1`
- Create: `Gemini-Gateway-AutoTrigger.Tests.ps1`

**Steps**
1. Add a regression test that fails against the current watcher because it has no persistent active-task lock or response-gated completion.
2. Implement state v2 with migration from v1, a persisted `active_task_id`, response validation, and one active task at a time.
3. Confirm Gemini is foreground before sending; send `GATEWAY_EXECUTE{ENTER}` in one call after `Shift+Escape`.
4. Add a self-test mode that exercises two tasks, mismatched response rejection, valid response completion, and restart recovery without touching the real queue or UI.
5. Run the regression test, then deploy with SHA-256 compare-and-swap and verified backup.
6. Restart the watcher and run a harmless live smoke task; verify the task receipt and log ordering before considering the repair complete.
