# gne/dispatch.py run_id forged-key strip — integration status

- **Source revision:** 484bd0a79fd8984ff2f4c8d680fa818f8cf0c82f (gne-stage1-hardening)
- **Original patch file:** Gateway/broker_gne_adapter/gne_dispatch_run_id.patch
- **Original patch SHA-256:** 80f2161b5aa7702f0b32ad82786a66c8e8f271d0a12c2aba0d4084c7298c1686
- **Integrated source:** Gateway/gne/dispatch.py
- **Integrated change:** caller-supplied run_id is stripped alongside actor, owner_agent, and task_id before trusted request_context values are applied.

## Status

**Applied in agenttaskbroker-integration-20261216. Do not reapply the patch.** The patch file is retained as historical evidence. Reverting this change would reintroduce caller-controlled run_id into GNE dispatch context and should only be done as an explicit code rollback.

## Verification

The regression test now imports and exercises the actual integrated gne.dispatch module; it no longer patches a temporary copy of the source.

Run from the integration worktree:

```powershell
$env:PYTHONPATH='Gateway'
.\.venv\Scripts\python.exe -m unittest Gateway\broker_gne_adapter\test_gne_dispatch_patch.py -v
```

Full adapter test suite: 46 tests, 1 expected skip; all remaining tests passed.
