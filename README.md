# Personal AI Gateway Sites source recovery

This repository contains source snapshots for the two existing ChatGPT Sites at their currently deployed source commits.

- `Gateway-Site/` — Gateway Remote Probe
- `Gemini-Site/` — Gemini Task Connector
- `EXPORT-MANIFEST.json` — deployed version IDs, source commits, routes, bindings, environment variable names, and database/migration references
- `SHA256SUMS.txt` — hashes of every exported Site source file

The working source branches matched the deployed commits and were clean at export time. No Site configuration, deployment, database, or secret was changed. Secret values, API keys, tokens, credentials, `.env` files, and DPAPI data are excluded.
