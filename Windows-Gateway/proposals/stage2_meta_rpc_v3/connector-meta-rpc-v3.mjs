/**
 * Personal AI Gateway — Isolated Worker Adapter Candidate v3 (`connector-meta-rpc-v3.mjs`)
 * Web-Standard APIs only (crypto.subtle, TextEncoder). Zero Node-only imports.
 *
 * v3 Fixes:
 * 1. Separates Stage-2 `idempotency_key` (`^[A-Za-z0-9._:-]{1,128}$`) from Gateway
 *    `gateway_calls.request_id` (`^[A-Za-z0-9_-]{1,64}$`) via `deriveWorkerGatewayRequestId`.
 *    Routes broker ops (`agent_task_*` / `broker_task_*`) strictly through injectable `brokerPort`.
 * 2. Enforces full recursive nested per-tool JSON Schema validation on `gw_call.arguments`
 *    before delegating to `bridgePort`.
 * 3. Fixes special synchronous tool routing for `gateway_device_status` (passes `{}` only,
 *    never injects `request_id`), `gateway_remote_ping` (`{ challenge }` only), and
 *    `gateway_job_status` (`{ job_id }` only).
 * 4. Preserves 86 existing Connector tools + 5 additive = 91 on `queueMatch` only,
 *    opaque `prin_<32-hex>` principal ID (zero raw `queue_hash` leakage), and raw GNE block.
 */

export const WORKER_FACADE_VERSION = '2.2.0-worker-candidate-v3';
export const STAGE2_IDEMPOTENCY_RE = /^[A-Za-z0-9._:-]{1,128}$/;
export const GATEWAY_REQUEST_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
export const SHA256_LOWER_RE = /^[0-9a-f]{64}$/;
export const MCP_REQUEST_MAX_BYTES = 270_000;
export const LEGACY_TOOL_COUNT = 86;
export const TOTAL_TOOLS_EXPOSED = 91;

const PRINCIPAL_DOMAIN = 'personal-ai-gateway:worker-principal:v3:';
const REQUEST_ID_DOMAIN = 'personal-ai-gateway:worker-gw-reqid:v3:';
const FORBIDDEN_AUTHORITY_KEYS = Object.freeze([
  'authenticated_principal', 'principal_id', 'role', 'roles', 'agent', 'agent_id',
  'actor', 'owner_agent', 'source_agent', 'run_id', 'queue_hash', 'device_id',
  'bytes_verified_by_trusted_source',
]);
const SPECIAL_NO_REQUEST_ID_TOOLS = Object.freeze(new Set([
  'gateway_device_status',
  'gateway_remote_ping',
  'gateway_job_status',
]));

const enc = new TextEncoder();

async function sha256Hex(text) {
  const buf = await crypto.subtle.digest('SHA-256', enc.encode(text));
  return Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, '0')).join('');
}

export async function deriveWorkerPrincipalId(queueHash) {
  if (typeof queueHash !== 'string' || !SHA256_LOWER_RE.test(queueHash)) {
    throw new Error('Invalid server-side queue_hash');
  }
  const h = await sha256Hex(`${PRINCIPAL_DOMAIN}${queueHash}`);
  return `prin_${h.slice(0, 32)}`;
}

/**
 * Deterministic safe mapping: Stage-2 principal-scoped idempotency_key -> Gateway request_id.
 */
export async function deriveWorkerGatewayRequestId(principalId, toolName, stage2IdempotencyKey) {
  if (!STAGE2_IDEMPOTENCY_RE.test(stage2IdempotencyKey)) {
    throw new Error('Invalid Stage-2 idempotency_key');
  }
  const h = await sha256Hex(`${REQUEST_ID_DOMAIN}${principalId}::${toolName}::${stage2IdempotencyKey}`);
  return `gw_${h.slice(0, 40)}`;
}

function dualOk(data) {
  return { content: [{ type: 'text', text: JSON.stringify(data) }], structuredContent: data };
}

function dualErr(code, message, retryable = false) {
  const payload = { ok: false, error: { code, message, retryable } };
  return { isError: true, content: [{ type: 'text', text: JSON.stringify(payload) }], structuredContent: payload };
}

/**
 * Recursive runtime schema validator for Worker candidate (enforces nested per-tool schemas).
 */
export function validateWorkerSchema(schema, value, path = '$') {
  if (!schema || typeof schema !== 'object') return null;

  if (schema.anyOf) {
    for (const branch of schema.anyOf) {
      if (validateWorkerSchema(branch, value, path) === null) return null;
    }
    return `${path} failed anyOf schema constraint.`;
  }
  if (schema.oneOf) {
    let matched = 0;
    for (const branch of schema.oneOf) {
      if (validateWorkerSchema(branch, value, path) === null) matched++;
    }
    return matched === 1 ? null : `${path} failed oneOf schema constraint.`;
  }
  if (Object.hasOwn(schema, 'const')) {
    return value === schema.const ? null : `${path} must equal ${JSON.stringify(schema.const)}.`;
  }
  if (schema.enum && !schema.enum.includes(value)) {
    return `${path} must be one of [${schema.enum.join(', ')}].`;
  }

  switch (schema.type) {
    case 'null':
      return value === null ? null : `${path} must be null.`;
    case 'boolean':
      return typeof value === 'boolean' ? null : `${path} must be boolean.`;
    case 'integer':
      if (!Number.isSafeInteger(value)) return `${path} must be integer.`;
      if (schema.minimum !== undefined && value < schema.minimum) return `${path} must be >= ${schema.minimum}.`;
      if (schema.maximum !== undefined && value > schema.maximum) return `${path} must be <= ${schema.maximum}.`;
      return null;
    case 'number':
      if (typeof value !== 'number' || !Number.isFinite(value)) return `${path} must be finite number.`;
      if (schema.exclusiveMinimum !== undefined && value <= schema.exclusiveMinimum) return `${path} must be > ${schema.exclusiveMinimum}.`;
      return null;
    case 'string':
      if (typeof value !== 'string' || /[\uD800-\uDFFF]/u.test(value) || value.includes('\0')) return `${path} must be valid UTF-8 string.`;
      if (schema.minLength !== undefined && value.length < schema.minLength) return `${path} length < ${schema.minLength}.`;
      if (schema.maxLength !== undefined && value.length > schema.maxLength) return `${path} length > ${schema.maxLength}.`;
      if (schema.pattern && !new RegExp(schema.pattern).test(value)) return `${path} failed pattern ${schema.pattern}.`;
      return null;
    case 'array':
      if (!Array.isArray(value)) return `${path} must be array.`;
      if (schema.minItems !== undefined && value.length < schema.minItems) return `${path} length < ${schema.minItems}.`;
      if (schema.maxItems !== undefined && value.length > schema.maxItems) return `${path} length > ${schema.maxItems}.`;
      if (schema.items) {
        for (let i = 0; i < value.length; i++) {
          const err = validateWorkerSchema(schema.items, value[i], `${path}[${i}]`);
          if (err) return err;
        }
      }
      return null;
    case 'object': {
      if (!value || typeof value !== 'object' || Array.isArray(value)) return `${path} must be object.`;
      const keys = Object.keys(value);
      if (Array.isArray(schema.required)) {
        for (const req of schema.required) {
          if (!Object.hasOwn(value, req)) return `${path} missing required property "${req}".`;
        }
      }
      const props = schema.properties || {};
      for (const k of keys) {
        if (Object.hasOwn(props, k)) {
          const err = validateWorkerSchema(props[k], value[k], `${path}.${k}`);
          if (err) return err;
        } else if (schema.additionalProperties === false) {
          return `${path} forbids unexpected property "${k}".`;
        } else if (schema.additionalProperties && typeof schema.additionalProperties === 'object') {
          const err = validateWorkerSchema(schema.additionalProperties, value[k], `${path}.${k}`);
          if (err) return err;
        }
      }
      return null;
    }
    default:
      return null;
  }
}

export const workerMetaRpcTools = Object.freeze([
  {
    name: 'gw_status',
    description: 'Read Connector Meta-RPC status, bridge health, opaque principal_id, and 86+5 tool counts. Accepts {} only.',
    inputSchema: { type: 'object', properties: {}, additionalProperties: false },
  },
  {
    name: 'gw_catalog',
    description: 'Discover role-filtered Gateway V8 operations from the active Connector registry.',
    inputSchema: {
      type: 'object',
      properties: {
        category: { type: 'string', enum: ['host_file', 'host_terminal', 'desktop', 'workspace', 'code', 'diagnostics', 'legacy_owner'] },
        query: { type: 'string', minLength: 1, maxLength: 64 },
        include_schemas: { type: 'boolean' },
        include_denied_summary: { type: 'boolean' },
      },
      additionalProperties: false,
    },
  },
  {
    name: 'gw_call',
    description: 'Invoke an authorized Gateway V8 operation with full nested schema validation, special sync routing for gateway_device_status, and safe Stage-2 idempotency_key -> Gateway request_id mapping.',
    inputSchema: {
      type: 'object',
      required: ['tool_name', 'arguments', 'idempotency_key'],
      properties: {
        tool_name: { type: 'string', minLength: 1, maxLength: 128 },
        arguments: { type: 'object' },
        idempotency_key: { type: 'string', minLength: 1, maxLength: 128, pattern: STAGE2_IDEMPOTENCY_RE.source },
        correlation: {
          type: 'object',
          properties: {
            correlation_id: { type: 'string', minLength: 1, maxLength: 128, pattern: '^[A-Za-z0-9._:-]{1,128}$' },
            root_task_id: { type: 'string', pattern: '^[0-9a-f]{32}$' },
            parent_task_id: { oneOf: [{ type: 'string', pattern: '^[0-9a-f]{32}$' }, { type: 'null' }] },
            hop_count: { type: 'integer', minimum: 0, maximum: 8 },
            max_hops: { type: 'integer', minimum: 1, maximum: 8 },
          },
          additionalProperties: false,
        },
      },
      additionalProperties: false,
    },
  },
  {
    name: 'gw_job_status',
    description: 'Read async Gateway job status/result by UUID job_id with dual text + structuredContent parity.',
    inputSchema: {
      type: 'object',
      required: ['job_id'],
      properties: { job_id: { type: 'string', pattern: UUID_RE.source } },
      additionalProperties: false,
    },
  },
  {
    name: 'gw_job_cancel',
    description: 'Cancel a queued Gateway job by UUID job_id without force-killing leased jobs.',
    inputSchema: {
      type: 'object',
      required: ['job_id'],
      properties: {
        job_id: { type: 'string', pattern: UUID_RE.source },
        reason: { type: 'string', minLength: 1, maxLength: 512 },
      },
      additionalProperties: false,
    },
  },
]);

export const workerMetaRpcToolNames = new Set(workerMetaRpcTools.map((t) => t.name));

function categorizeOp(op) {
  if (op === 'gemini_queue_enqueue') return 'legacy_owner';
  if (op.startsWith('host_file_')) return 'host_file';
  if (op.startsWith('host_terminal_')) return 'host_terminal';
  if (op.startsWith('desktop_')) return 'desktop';
  if (op.startsWith('workspace_') || op.startsWith('artifact_')) return 'workspace';
  if (op.startsWith('code_') || op.startsWith('managed_') || op.startsWith('multi_') || op.startsWith('native_') || op.startsWith('advanced_')) return 'code';
  return 'diagnostics';
}

function hasUnexpectedKeys(obj, allowedSet) {
  return Object.keys(obj).find((k) => !allowedSet.has(k)) || null;
}

export function createConnectorMetaRpcAdapterV3({ bridgePort, brokerPort = null }) {
  if (!bridgePort || !Array.isArray(bridgePort.existing86Tools) || bridgePort.existing86Tools.length !== LEGACY_TOOL_COUNT) {
    throw new Error(`bridgePort.existing86Tools must contain exact ${LEGACY_TOOL_COUNT} existing tools.`);
  }
  const toolByName = new Map(bridgePort.gatewayTools.map((t) => [t.name, t]));
  const merged91Tools = Object.freeze([...bridgePort.existing86Tools, ...workerMetaRpcTools]);

  return {
    listTools({ isQueueRoute, taskTools }) {
      return isQueueRoute ? merged91Tools : taskTools;
    },

    async handleToolCall({ db, queue, name, args, now = Date.now(), roles = ['peer'], agent = 'gemini' }) {
      if (!queue || !SHA256_LOWER_RE.test(queue.queue_hash || '')) {
        return dualErr('FORBIDDEN_CAPABILITY', 'Task or tool not authorized');
      }
      if (!args || typeof args !== 'object' || Array.isArray(args)) {
        return dualErr('INVALID_ARGUMENTS', 'Arguments must be a JSON object.');
      }
      if (enc.encode(JSON.stringify(args)).length > MCP_REQUEST_MAX_BYTES) {
        return dualErr('PAYLOAD_TOO_LARGE', `Request exceeds ${MCP_REQUEST_MAX_BYTES} bytes.`);
      }

      const principalId = await deriveWorkerPrincipalId(queue.queue_hash);
      const roleSet = new Set(roles);

      if (name === 'gw_status') {
        if (Object.keys(args).length !== 0) return dualErr('SCHEMA_VALIDATION_FAILED', 'gw_status accepts {} only.');
        const health = await bridgePort.getBridgeHealth(db, queue.queue_hash, now);
        const brokerMeta = brokerPort?.getStatusSummary ? await brokerPort.getStatusSummary(principalId) : null;
        return dualOk({
          facade_version: WORKER_FACADE_VERSION,
          device_id: health.device_id,
          bridge_online: Boolean(health.online),
          last_seen: health.last_seen ?? null,
          authenticated_agent: agent,
          principal_id: principalId,
          roles: [...roleSet].sort(),
          legacy_tools_preserved: LEGACY_TOOL_COUNT,
          total_tools_exposed: merged91Tools.length,
          queue_pending_count: health.pending_count ?? 0,
          queue_pending_limit: 32,
          ...(brokerMeta ? { broker_port: brokerMeta } : {}),
        });
      }

      if (name === 'gw_catalog') {
        const badKey = hasUnexpectedKeys(args, new Set(['category', 'query', 'include_schemas', 'include_denied_summary']));
        if (badKey) return dualErr('SCHEMA_VALIDATION_FAILED', `Unexpected gw_catalog field: ${badKey}`);
        const { category, query, include_schemas = false, include_denied_summary = false } = args;
        if (typeof include_schemas !== 'boolean' || typeof include_denied_summary !== 'boolean') {
          return dualErr('SCHEMA_VALIDATION_FAILED', 'Boolean flags required.');
        }
        const tools = [];
        for (const t of bridgePort.gatewayTools) {
          const op = bridgePort.opByToolName.get(t.name) || t.name.replace(/^gateway_/, '');
          if (bridgePort.deniedOperations.has(op)) continue;
          const cat = categorizeOp(op);
          if (category && cat !== category) continue;
          if (query && !t.name.toLowerCase().includes(String(query).toLowerCase()) && !op.toLowerCase().includes(String(query).toLowerCase())) continue;
          const entry = {
            name: t.name,
            operation: op,
            category: cat,
            scope: 'peer_symmetric',
            mutating: bridgePort.mutatingOperations.has(op),
            async: !SPECIAL_NO_REQUEST_ID_TOOLS.has(t.name),
            description: t.description,
          };
          if (include_schemas) entry.input_schema = t.inputSchema;
          tools.push(entry);
        }
        const out = {
          facade_version: WORKER_FACADE_VERSION,
          authenticated_agent: agent,
          principal_id: principalId,
          roles: [...roleSet].sort(),
          legacy_tools_preserved: LEGACY_TOOL_COUNT,
          total_tools_exposed: merged91Tools.length,
          count: tools.length,
          tools,
        };
        if (include_denied_summary) {
          out.denied_summary = [...bridgePort.deniedOperations].map((op) => ({
            name: `gateway_${op}`,
            reason: 'Owner-only operation filtered from peer catalog.',
          }));
        }
        return dualOk(out);
      }

      if (name === 'gw_call') {
        const badKey = hasUnexpectedKeys(args, new Set(['tool_name', 'arguments', 'idempotency_key', 'correlation']));
        if (badKey) return dualErr('SCHEMA_VALIDATION_FAILED', `Unexpected gw_call field: ${badKey}`);
        const gwCallSchema = workerMetaRpcTools.find((tool) => tool.name === 'gw_call').inputSchema;
        const envelopeError = validateWorkerSchema(gwCallSchema, args, 'gw_call');
        if (envelopeError) return dualErr('SCHEMA_VALIDATION_FAILED', envelopeError);
        const { tool_name, arguments: opArgs, idempotency_key, correlation = {} } = args;
        if (typeof tool_name !== 'string' || !tool_name.trim()) {
          return dualErr('SCHEMA_VALIDATION_FAILED', 'tool_name must be a non-empty string.');
        }
        if (!opArgs || typeof opArgs !== 'object' || Array.isArray(opArgs)) {
          return dualErr('SCHEMA_VALIDATION_FAILED', 'arguments must be an object.');
        }
        if (typeof idempotency_key !== 'string' || !STAGE2_IDEMPOTENCY_RE.test(idempotency_key)) {
          return dualErr('SCHEMA_VALIDATION_FAILED', 'idempotency_key must match Stage-2 ^[A-Za-z0-9._:-]{1,128}$.');
        }
        for (const forbidden of FORBIDDEN_AUTHORITY_KEYS) {
          if (Object.hasOwn(opArgs, forbidden)) {
            return dualErr('IDENTITY_SPOOF_REJECTED', `Caller-supplied field forbidden: ${forbidden}`);
          }
        }
        if (tool_name.startsWith('agent_task_') || tool_name.startsWith('broker_task_')) {
          if (brokerPort?.invoke) {
            try {
              const res = await brokerPort.invoke({
                principalId,
                agent,
                roles: [...roleSet],
                toolName: tool_name,
                args: opArgs,
                idempotencyKey: idempotency_key,
                correlation,
              });
              if (res && res.ok === false) {
                return dualErr(res.error?.code || 'EXECUTION_FAILED', res.error?.message || 'Broker operation failed.', Boolean(res.error?.retryable));
              }
              return dualOk(res);
            } catch (err) {
              const code = typeof err?.code === 'string' ? err.code : 'EXECUTION_FAILED';
              const message = typeof err?.message === 'string' ? err.message.slice(0, 2000) : 'Broker operation failed.';
              return dualErr(code, message, Boolean(err?.retryable));
            }
          }
          return dualErr('PLANE_MISMATCH', 'Broker operations require BrokerPort and must not be queued into gateway_calls.');
        }
        if (tool_name.startsWith('gne_')) {
          return dualErr('FORBIDDEN_CAPABILITY', 'Raw GNE tools are blocked pending Hydrogen A P0 guard fixes.');
        }
        if (tool_name === 'gateway_gemini_queue_enqueue' || bridgePort.deniedOperations.has(tool_name.replace(/^gateway_/, ''))) {
          return dualErr('FORBIDDEN_CAPABILITY', `Tool ${tool_name} requires owner approval.`);
        }

        const toolDef = toolByName.get(tool_name);
        if (!toolDef) return dualErr('UNKNOWN_TOOL', `Unknown or unauthorized tool: ${tool_name}`);

        // (4) Enforce full nested per-tool schema BEFORE calling bridgePort
        if (toolDef.inputSchema) {
          // Strip request_id from required check when caller passes Stage-2 idempotency_key at gw_call level
          const effectiveSchema = {
            ...toolDef.inputSchema,
            required: Array.isArray(toolDef.inputSchema.required)
              ? toolDef.inputSchema.required.filter((k) => k !== 'request_id')
              : undefined,
          };
          const schemaErr = validateWorkerSchema(effectiveSchema, opArgs, `gw_call.arguments(${tool_name})`);
          if (schemaErr) return dualErr('SCHEMA_VALIDATION_FAILED', schemaErr);
        }

        // (5) Special synchronous routing: NEVER inject request_id into gateway_device_status / remote_ping / job_status
        if (SPECIAL_NO_REQUEST_ID_TOOLS.has(tool_name)) {
          return bridgePort.callGatewayTool(db, tool_name, { ...opArgs }, now, queue.queue_hash);
        }

        // (1) Safe deterministic mapping from Stage-2 idempotency_key to Gateway request_id
        const gwRequestId = await deriveWorkerGatewayRequestId(principalId, tool_name, idempotency_key);
        return bridgePort.callGatewayTool(db, tool_name, { ...opArgs, request_id: gwRequestId }, now, queue.queue_hash);
      }

      if (name === 'gw_job_status') {
        const badKey = hasUnexpectedKeys(args, new Set(['job_id']));
        if (badKey || typeof args.job_id !== 'string' || !UUID_RE.test(args.job_id)) {
          return dualErr('SCHEMA_VALIDATION_FAILED', 'gw_job_status requires exact { job_id: UUID }.');
        }
        return bridgePort.callGatewayTool(db, 'gateway_job_status', { job_id: args.job_id }, now, queue.queue_hash);
      }

      if (name === 'gw_job_cancel') {
        const badKey = hasUnexpectedKeys(args, new Set(['job_id', 'reason']));
        if (badKey || typeof args.job_id !== 'string' || !UUID_RE.test(args.job_id)) {
          return dualErr('SCHEMA_VALIDATION_FAILED', 'gw_job_cancel requires valid UUID job_id.');
        }
        return bridgePort.cancelGatewayJob(db, args.job_id, now, queue.queue_hash);
      }

      return dualErr('UNKNOWN_TOOL', `Unknown Meta-RPC tool: ${name}`);
    },
  };
}
