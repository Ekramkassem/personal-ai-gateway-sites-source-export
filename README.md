# Personal AI Gateway — source workspace

This public repository contains three separate source components. They are intentionally kept in separate directories because they have different runtimes, databases, credentials, and deployment lifecycles.

## Components

### Gemini-Site/ — deployed Gemini Connector

Cloudflare Worker source for the Gemini Task Connector. This is the active Windows Provider Bridge origin. Its D1 migration chain includes 0000 through 0004. The deployed Worker and its existing credentials must be preserved; never rotate BRIDGE_KEY as part of the Gateway Site migration.

### Gateway-Site/ — ChatGPT Gateway Cloudflare candidate

Cloudflare Worker source for the ChatGPT-facing Gateway, including owner-only OAuth 2.1 and the two MCP routes /mcp and /clone/mcp. It is not yet the production replacement for the existing ChatGPT Site.

Important deployment gates:
- Provision a dedicated Gateway D1 database and OAuth KV namespace; do not reuse Gemini D1.
- Migrate the old Gateway Site's device and job state before changing the Windows bridge.
- Verify OAuth and both MCP routes live.
- Keep PROXY_ROUTES_VERIFIED=false until the routes are protected and verified.
- Keep the existing ChatGPT Site available as rollback until end-to-end result recovery is proven.

See Gateway-Site/docs/DEPLOY-HANDOFF-20261217.md.

### Windows-Gateway/ — Windows V13 + GNE + AgentTaskBroker

The complete Windows-side release source that was absent from the initial export. It includes Gateway V13, the 19-tool GNE engine, AgentTaskBroker integration, the current terminal hardlink fix, and its current source-pin manifest.

See Windows-Gateway/README.md for provenance, test evidence, runtime status, exclusions, and restore layout.

## Source and secret handling

This repository is a source export, not a dump of live machine state. DPAPI blobs, bridge keys, queue capability URLs, Cloudflare API tokens, OAuth client secrets, local root grants, and runtime databases are not stored here. Keep them in their existing secure stores and Worker/GitHub secrets.

## Branch

Current integration branch: gateway-cloudflare-migration-20261217.

It intentionally remains separate from main; do not merge it simply to deploy. Deployment should use the component-specific workflow and the gates documented in that component's README.
