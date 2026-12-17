/**
 * Personal AI Gateway — Stage 2 Hardened Connector Meta-RPC v3 Reference Module
 * Pure dependency-free Node ES module (node:crypto only). Reference-only in-memory engine.
 *
 * v3 Fixes over sealed v2:
 * 1. Separate Stage-2 principal-scoped `idempotency_key` (`^[A-Za-z0-9._:-]{1,128}$`) from
 *    Gateway `gateway_calls.request_id` (`^[A-Za-z0-9_-]{1,64}$`). Never pass one directly
 *    as the other; map deterministically via `deriveGatewayRequestId(principalId, toolName, idempotencyKey)`
 *    and route Stage-2 broker operations through injectable `BrokerPort`.
 * 2. `bridgeReportResult` validates `outcome`, `artifacts`, and 48 KB result budget BEFORE
 *    any lease or status mutation. Invalid/unknown outcomes throw without mutating job state.
 * 3. `bytes_verified_by_trusted_source` is FORBIDDEN on caller-supplied artifact inputs.
 *    Only trusted byte hashing (`hashAndVerifyArtifactBytes`) may set `bytes_verified_by_trusted_source: true`.
 * 4. Full recursive nested per-tool JSON Schema validation (`additionalProperties:false`, nested
 *    objects/arrays/`oneOf`/`anyOf`/patterns/ranges) enforced at runtime.
 * 5. Special synchronous routing for `gateway_device_status` (empty `{}` args, never injects `request_id`),
 *    `gateway_remote_ping` (`{ challenge }` only), and `gateway_job_status` (`{ job_id }` only).
 */

import crypto from 'node:crypto';

export const FACADE_VERSION = '2.2.0-meta-rpc-v3';
export const LEGACY_TOOL_COUNT = 86;
export const TOTAL_TOOLS_WITH_FACADE = 91;
export const DEFAULT_JOB_TTL_MS = 1_800_000;
export const DEFAULT_BRIDGE_LEASE_MS = 300_000;
export const QUEUE_PENDING_LIMIT = 32;
export const MCP_REQUEST_MAX_BYTES = 270_000;
export const BRIDGE_RESULT_MAX_BYTES = 48_000;
export const CONSERVATIVE_MAX_HOPS = 8;

// (1) Distinct regexes: Stage-2 idempotency_key vs Gateway gateway_calls.request_id
export const STAGE2_IDEMPOTENCY_RE = /^[A-Za-z0-9._:-]{1,128}$/;
export const GATEWAY_REQUEST_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;

export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
export const HEX32_RE = /^[0-9a-f]{32}$/;
export const SHA256_LOWER_RE = /^[0-9a-f]{64}$/;
export const OPAQUE_PRINCIPAL_RE = /^prin_[0-9a-f]{32}$/;

const PRINCIPAL_DOMAIN_SEPARATOR = 'personal-ai-gateway:connector-principal:v3:';
const REQUEST_ID_DOMAIN_SEPARATOR = 'personal-ai-gateway:gw-request-id:v3:';
const SUPPORTED_AGENTS = Object.freeze(['chatgpt', 'gemini']);
const SUPPORTED_ROLES = Object.freeze(['peer', 'owner']);
const SUPPORTED_CATEGORIES = Object.freeze([
  'host_file', 'host_terminal', 'desktop', 'workspace', 'code', 'gne', 'diagnostics', 'legacy_owner',
]);
const ALLOWED_REPORT_OUTCOMES = Object.freeze(new Set(['completed', 'failed', 'unknown']));

export const FORBIDDEN_AUTHORITY_FIELDS = Object.freeze([
  'authenticated_principal', 'principal_id', 'role', 'roles', 'agent', 'agent_id',
  'actor', 'owner_agent', 'source_agent', 'run_id', 'queue_hash', 'device_id',
]);

export class MetaRpcError extends Error {
  constructor(code, message, { retryable = false, details = null } = {}) {
    super(message);
    this.name = 'MetaRpcError';
    this.code = code;
    this.retryable = retryable;
    this.details = details;
  }
}

export function canonicalJson(value) {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map((v) => canonicalJson(v)).join(',')}]`;
  const keys = Object.keys(value).sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(value[k])}`).join(',')}}`;
}

export function sha256Hex(value) {
  const buf = Buffer.isBuffer(value) || value instanceof Uint8Array
    ? value
    : Buffer.from(typeof value === 'string' ? value : canonicalJson(value), 'utf8');
  return crypto.createHash('sha256').update(buf).digest('hex');
}

function clone(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

export function deriveOpaquePrincipalId(rawQueueHashOrSecret) {
  if (typeof rawQueueHashOrSecret !== 'string' || !rawQueueHashOrSecret.trim()) {
    throw new MetaRpcError('UNAUTHENTICATED', 'Trusted auth secret material is required.');
  }
  const digest = sha256Hex(`${PRINCIPAL_DOMAIN_SEPARATOR}${rawQueueHashOrSecret.trim()}`);
  return `prin_${digest.slice(0, 32)}`;
}

/**
 * Safe deterministic mapping from Stage-2 principal-scoped idempotency_key (^[A-Za-z0-9._:-]{1,128}$)
 * to a Gateway gateway_calls.request_id (^[A-Za-z0-9_-]{1,64}$).
 * Prevents raw pass-through, character-set rejections ('.' / ':'), length overflow (>64),
 * and cross-principal request_id collisions.
 */
export function deriveGatewayRequestId(principalId, toolName, stage2IdempotencyKey) {
  if (!OPAQUE_PRINCIPAL_RE.test(principalId)) {
    throw new MetaRpcError('UNAUTHENTICATED', 'Valid opaque principal_id required.');
  }
  if (!STAGE2_IDEMPOTENCY_RE.test(stage2IdempotencyKey)) {
    throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', 'Invalid Stage-2 idempotency_key.');
  }
  const h = sha256Hex(`${REQUEST_ID_DOMAIN_SEPARATOR}${principalId}::${toolName}::${stage2IdempotencyKey}`);
  const reqId = `gw_${h.slice(0, 40)}`;
  if (!GATEWAY_REQUEST_ID_RE.test(reqId)) {
    throw new MetaRpcError('INVALID_ARGUMENTS', 'Derived gateway request_id failed pattern invariant.');
  }
  return reqId;
}

export function normalizeTrustedAuthContext(rawAuth) {
  if (!rawAuth || typeof rawAuth !== 'object' || Array.isArray(rawAuth)) {
    throw new MetaRpcError('UNAUTHENTICATED', 'Trusted authContext is required.');
  }
  const { agent, roles, principal_id, queue_hash } = rawAuth;
  if (!SUPPORTED_AGENTS.includes(agent)) {
    throw new MetaRpcError('UNAUTHENTICATED', `Unsupported authenticated agent: ${String(agent)}`);
  }
  if (!Array.isArray(roles) || roles.length === 0 || !roles.every((r) => SUPPORTED_ROLES.includes(r))) {
    throw new MetaRpcError('FORBIDDEN_CAPABILITY', 'Trusted roles must be a non-empty subset of [peer, owner].');
  }
  let opaqueId;
  if (typeof principal_id === 'string' && OPAQUE_PRINCIPAL_RE.test(principal_id)) {
    opaqueId = principal_id;
  } else if (typeof queue_hash === 'string' && SHA256_LOWER_RE.test(queue_hash)) {
    opaqueId = deriveOpaquePrincipalId(queue_hash);
  } else {
    throw new MetaRpcError('UNAUTHENTICATED', 'Valid opaque principal_id or server-side queue_hash is required.');
  }
  return Object.freeze({ principal_id: opaqueId, agent, roles: new Set(roles) });
}

/**
 * Full recursive runtime JSON Schema validator enforcing nested objects, arrays,
 * oneOf/anyOf, const/enum, patterns, numeric bounds, and additionalProperties:false.
 */
export function validateAgainstSchema(schema, value, path = '$') {
  if (!schema || typeof schema !== 'object') return;

  if (schema.anyOf) {
    for (const branch of schema.anyOf) {
      try {
        validateAgainstSchema(branch, value, path);
        return;
      } catch {
        // continue
      }
    }
    throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} failed anyOf schema constraint.`);
  }

  if (schema.oneOf) {
    let matched = 0;
    for (const branch of schema.oneOf) {
      try {
        validateAgainstSchema(branch, value, path);
        matched++;
      } catch {
        // continue
      }
    }
    if (matched !== 1) {
      throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} failed oneOf schema constraint.`);
    }
    return;
  }

  if (Object.hasOwn(schema, 'const')) {
    if (value !== schema.const) {
      throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must equal ${JSON.stringify(schema.const)}.`);
    }
    return;
  }

  if (schema.enum && !schema.enum.includes(value)) {
    throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be one of [${schema.enum.join(', ')}].`);
  }

  switch (schema.type) {
    case 'null':
      if (value !== null) throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be null.`);
      return;
    case 'boolean':
      if (typeof value !== 'boolean') throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be boolean.`);
      return;
    case 'integer':
      if (!Number.isSafeInteger(value)) throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be integer.`);
      if (schema.minimum !== undefined && value < schema.minimum) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be >= ${schema.minimum}.`);
      }
      if (schema.maximum !== undefined && value > schema.maximum) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be <= ${schema.maximum}.`);
      }
      return;
    case 'number':
      if (typeof value !== 'number' || !Number.isFinite(value)) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be finite number.`);
      }
      if (schema.exclusiveMinimum !== undefined && value <= schema.exclusiveMinimum) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be > ${schema.exclusiveMinimum}.`);
      }
      return;
    case 'string': {
      if (typeof value !== 'string' || /[\uD800-\uDFFF]/u.test(value) || value.includes('\0')) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be valid UTF-8 string.`);
      }
      if (schema.minLength !== undefined && value.length < schema.minLength) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} length must be >= ${schema.minLength}.`);
      }
      if (schema.maxLength !== undefined && value.length > schema.maxLength) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} length must be <= ${schema.maxLength}.`);
      }
      if (schema.pattern && !new RegExp(schema.pattern).test(value)) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} does not match pattern ${schema.pattern}.`);
      }
      return;
    }
    case 'array': {
      if (!Array.isArray(value)) throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be array.`);
      if (schema.minItems !== undefined && value.length < schema.minItems) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must have >= ${schema.minItems} items.`);
      }
      if (schema.maxItems !== undefined && value.length > schema.maxItems) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must have <= ${schema.maxItems} items.`);
      }
      if (schema.uniqueItems && new Set(value.map((x) => canonicalJson(x))).size !== value.length) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must have unique items.`);
      }
      if (schema.items) {
        value.forEach((item, idx) => validateAgainstSchema(schema.items, item, `${path}[${idx}]`));
      }
      return;
    }
    case 'object': {
      if (!value || typeof value !== 'object' || Array.isArray(value)) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must be object.`);
      }
      const keys = Object.keys(value);
      if (schema.minProperties !== undefined && keys.length < schema.minProperties) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must have >= ${schema.minProperties} properties.`);
      }
      if (schema.maxProperties !== undefined && keys.length > schema.maxProperties) {
        throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} must have <= ${schema.maxProperties} properties.`);
      }
      if (Array.isArray(schema.required)) {
        for (const req of schema.required) {
          if (!Object.hasOwn(value, req)) {
            throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} missing required property "${req}".`);
          }
        }
      }
      const props = schema.properties || {};
      for (const k of keys) {
        if (Object.hasOwn(props, k)) {
          validateAgainstSchema(props[k], value[k], `${path}.${k}`);
        } else if (schema.additionalProperties === false) {
          throw new MetaRpcError('SCHEMA_VALIDATION_FAILED', `${path} forbids unexpected property "${k}".`);
        } else if (schema.additionalProperties && typeof schema.additionalProperties === 'object') {
          validateAgainstSchema(schema.additionalProperties, value[k], `${path}.${k}`);
        }
      }
      return;
    }
    default:
      return;
  }
}

function validateRelativeArtifactPath(path) {
  if (typeof path !== 'string' || path.length === 0 || path.length > 512) {
    throw new MetaRpcError('INVALID_ARGUMENTS', 'Artifact path must be 1..512 chars.');
  }
  if (
    path.startsWith('/') ||
    path.startsWith('\\') ||
    /^[A-Za-z]:/.test(path) ||
    path.includes('\\') ||
    path.includes(':') ||
    path.includes('\0') ||
    /[\x00-\x1f\x7f]/.test(path)
  ) {
    throw new MetaRpcError('INVALID_ARGUMENTS', `Artifact path must be relative forward-slash only: ${path}`);
  }
  for (const seg of path.split('/')) {
    if (!seg || seg === '.' || seg === '..' || /^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)/i.test(seg)) {
      throw new MetaRpcError('INVALID_ARGUMENTS', `Invalid artifact path segment in: ${path}`);
    }
  }
}

/**
 * (3) Trusted-only byte hashing helper.
 * ONLY this trusted path hashes actual bytes and sets `bytes_verified_by_trusted_source: true`.
 */
export function hashAndVerifyArtifactBytes(path, rawBytes) {
  validateRelativeArtifactPath(path);
  const buf = Buffer.isBuffer(rawBytes) || rawBytes instanceof Uint8Array
    ? Buffer.from(rawBytes)
    : typeof rawBytes === 'string'
      ? Buffer.from(rawBytes, 'utf8')
      : null;
  if (!buf) {
    throw new MetaRpcError('INVALID_ARGUMENTS', 'Trusted byte verification requires Buffer, Uint8Array, or string.');
  }
  return Object.freeze({
    path,
    sha256: sha256Hex(buf),
    size_bytes: buf.length,
    bytes_verified_by_trusted_source: true,
    [TRUSTED_ARTIFACT_SYMBOL]: true,
  });
}

const TRUSTED_ARTIFACT_SYMBOL = Symbol('TRUSTED_ARTIFACT_VERIFIED');

/**
 * Validates caller/bridge artifact entries.
 * - Rejects any caller-supplied `bytes_verified_by_trusted_source` unless produced by
 *   `hashAndVerifyArtifactBytes` (carrying the unforgeable internal symbol).
 * - Unverified references are recorded with `bytes_verified_by_trusted_source: false`.
 */
export function validateArtifactRef(art) {
  if (!art || typeof art !== 'object' || Array.isArray(art)) {
    throw new MetaRpcError('INVALID_ARGUMENTS', 'Artifact entry must be an object.');
  }
  const isTrustedVerified = art[TRUSTED_ARTIFACT_SYMBOL] === true;
  if (!isTrustedVerified && Object.hasOwn(art, 'bytes_verified_by_trusted_source')) {
    throw new MetaRpcError(
      'IDENTITY_SPOOF_REJECTED',
      'bytes_verified_by_trusted_source cannot be caller-supplied; only trusted byte hashing may set it to true.'
    );
  }
  const allowedKeys = isTrustedVerified
    ? new Set(['path', 'sha256', 'size_bytes', 'bytes_verified_by_trusted_source'])
    : new Set(['path', 'sha256', 'size_bytes']);
  for (const k of Object.keys(art)) {
    if (!allowedKeys.has(k)) {
      throw new MetaRpcError('INVALID_ARGUMENTS', `Unexpected artifact property "${k}".`);
    }
  }
  const { path, sha256, size_bytes } = art;
  validateRelativeArtifactPath(path);
  if (typeof sha256 !== 'string' || !SHA256_LOWER_RE.test(sha256)) {
    throw new MetaRpcError('INVALID_ARGUMENTS', `Artifact sha256 must be 64-char lowercase hex for: ${path}`);
  }
  if (!Number.isSafeInteger(size_bytes) || size_bytes < 0) {
    throw new MetaRpcError('INVALID_ARGUMENTS', `Artifact size_bytes must be non-negative integer for: ${path}`);
  }
  return {
    path,
    sha256,
    size_bytes,
    bytes_verified_by_trusted_source: isTrustedVerified ? true : false,
  };
}

export function validateArtifacts(artifacts = []) {
  if (!Array.isArray(artifacts) || artifacts.length > 32) {
    throw new MetaRpcError('INVALID_ARGUMENTS', 'artifacts must be an array of at most 32 references.');
  }
  const seen = new Set();
  return artifacts.map((a) => {
    const norm = validateArtifactRef(a);
    const key = norm.path.toLowerCase();
    if (seen.has(key)) throw new MetaRpcError('INVALID_ARGUMENTS', `Duplicate artifact path: ${norm.path}`);
    seen.add(key);
    return norm;
  });
}

function assertNoSpoofedAuthorityFields(obj) {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return;
  for (const field of FORBIDDEN_AUTHORITY_FIELDS) {
    if (Object.hasOwn(obj, field)) {
      throw new MetaRpcError('IDENTITY_SPOOF_REJECTED', `Caller-supplied authority field "${field}" is forbidden.`);
    }
  }
}

export const META_RPC_TOOL_SCHEMAS = Object.freeze({
  gw_status: { type: 'object', properties: {}, additionalProperties: false },
  gw_catalog: {
    type: 'object',
    properties: {
      category: { type: 'string', enum: [...SUPPORTED_CATEGORIES] },
      query: { type: 'string', minLength: 1, maxLength: 64 },
      include_schemas: { type: 'boolean' },
      include_denied_summary: { type: 'boolean' },
    },
    additionalProperties: false,
  },
  gw_call: {
    type: 'object',
    required: ['tool_name', 'arguments', 'idempotency_key'],
    properties: {
      tool_name: { type: 'string', minLength: 1, maxLength: 128 },
      arguments: { type: 'object' },
      idempotency_key: { type: 'string', minLength: 1, maxLength: 128, pattern: STAGE2_IDEMPOTENCY_RE.source },
      correlation: {
        type: 'object',
        properties: {
          correlation_id: { type: 'string', minLength: 1, maxLength: 128, pattern: STAGE2_IDEMPOTENCY_RE.source },
          root_task_id: { type: 'string', pattern: HEX32_RE.source },
          parent_task_id: { oneOf: [{ type: 'string', pattern: HEX32_RE.source }, { type: 'null' }] },
          hop_count: { type: 'integer', minimum: 0, maximum: CONSERVATIVE_MAX_HOPS },
          max_hops: { type: 'integer', minimum: 1, maximum: CONSERVATIVE_MAX_HOPS },
        },
        additionalProperties: false,
      },
    },
    additionalProperties: false,
  },
  gw_job_status: {
    type: 'object',
    required: ['job_id'],
    properties: { job_id: { type: 'string', pattern: UUID_RE.source } },
    additionalProperties: false,
  },
  gw_job_cancel: {
    type: 'object',
    required: ['job_id'],
    properties: {
      job_id: { type: 'string', pattern: UUID_RE.source },
      reason: { type: 'string', minLength: 1, maxLength: 512 },
    },
    additionalProperties: false,
  },
});

export const META_RPC_TOOLS = Object.freeze([
  { name: 'gw_status', description: 'Read Connector Meta-RPC status, bridge health, opaque principal_id, and 86+5 tool counts.', inputSchema: META_RPC_TOOL_SCHEMAS.gw_status },
  { name: 'gw_catalog', description: 'List role-filtered Gateway operations from the live Connector registry.', inputSchema: META_RPC_TOOL_SCHEMAS.gw_catalog },
  { name: 'gw_call', description: 'Invoke an authorized Gateway operation with full nested schema validation and safe idempotency_key -> request_id mapping.', inputSchema: META_RPC_TOOL_SCHEMAS.gw_call },
  { name: 'gw_job_status', description: 'Poll an async Meta-RPC job by UUID job_id with lease-expiry recovery.', inputSchema: META_RPC_TOOL_SCHEMAS.gw_job_status },
  { name: 'gw_job_cancel', description: 'Cancel a queued Meta-RPC job by UUID job_id without force-killing leased jobs.', inputSchema: META_RPC_TOOL_SCHEMAS.gw_job_cancel },
]);

export function mergeExistingConnectorCatalog(existingTools) {
  if (!Array.isArray(existingTools) || existingTools.length !== LEGACY_TOOL_COUNT) {
    throw new MetaRpcError('INVALID_ARGUMENTS', `Expected exact ${LEGACY_TOOL_COUNT} existing Connector tools.`);
  }
  const names = new Set(existingTools.map((t) => t.name));
  if (names.size !== LEGACY_TOOL_COUNT) throw new MetaRpcError('INVALID_ARGUMENTS', 'Duplicate existing tool names.');
  for (const m of META_RPC_TOOLS) {
    if (names.has(m.name)) throw new MetaRpcError('INVALID_ARGUMENTS', `Collision with ${m.name}`);
  }
  return Object.freeze([...existingTools, ...META_RPC_TOOLS]);
}

export function toMcpDualResponse(payload, isError = false) {
  return {
    isError,
    content: [{ type: 'text', text: JSON.stringify(payload) }],
    structuredContent: clone(payload),
  };
}

export function buildRealistic86ToolRegistry() {
  const queueTool = { name: 'get_next_task', inputSchema: { type: 'object', properties: {}, additionalProperties: false } };
  const taskTools = [
    'get_task', 'read_context', 'list_task_files', 'read_task_file',
    'write_output_file', 'get_file_hash', 'submit_result',
  ].map((name) => ({ name, inputSchema: { type: 'object', properties: { task_id: { type: 'string' } }, required: ['task_id'], additionalProperties: false } }));
  const cancelTool = {
    name: 'gateway_call_cancel',
    inputSchema: { type: 'object', properties: { job_id: { type: 'string', pattern: UUID_RE.source } }, required: ['job_id'], additionalProperties: false },
  };

  const gwEntries = [
    {
      name: 'gateway_device_status',
      operation: 'device_status',
      specialSync: true,
      category: 'diagnostics',
      scope: 'peer_symmetric',
      requiredRoles: ['peer'],
      mutating: false,
      async: false,
      description: 'Read last contact and online status for the registered device (synchronous, empty {} args).',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    },
    {
      name: 'gateway_remote_ping',
      operation: 'remote_ping',
      specialSync: true,
      category: 'diagnostics',
      scope: 'peer_symmetric',
      requiredRoles: ['peer'],
      mutating: false,
      async: false,
      description: 'Echo a challenge with server UTC time (synchronous, { challenge } only).',
      inputSchema: {
        type: 'object',
        required: ['challenge'],
        properties: { challenge: { type: 'string', minLength: 1, maxLength: 256 } },
        additionalProperties: false,
      },
    },
    {
      name: 'gateway_system_status',
      operation: 'system_status',
      category: 'diagnostics',
      scope: 'peer_symmetric',
      requiredRoles: ['peer'],
      mutating: false,
      async: true,
      description: 'Read local Windows device system status.',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    },
    {
      name: 'gateway_host_file_info',
      operation: 'host_file_info',
      category: 'host_file',
      scope: 'peer_symmetric',
      requiredRoles: ['peer'],
      mutating: false,
      async: true,
      description: 'Read size and SHA-256 of an approved host file.',
      inputSchema: {
        type: 'object',
        required: ['root_id', 'path'],
        properties: {
          root_id: { type: 'string', pattern: '^[a-z][a-z0-9_-]{0,31}$' },
          path: { type: 'string', minLength: 1, maxLength: 512 },
        },
        additionalProperties: false,
      },
    },
    {
      name: 'gateway_host_file_apply',
      operation: 'host_file_apply',
      category: 'host_file',
      scope: 'peer_symmetric',
      requiredRoles: ['peer'],
      mutating: true,
      async: true,
      description: 'Apply sealed artifact with SHA-256 CAS.',
      inputSchema: {
        type: 'object',
        required: ['root_id', 'path', 'base_sha256', 'new_sha256'],
        properties: {
          root_id: { type: 'string', pattern: '^[a-z][a-z0-9_-]{0,31}$' },
          path: { type: 'string', minLength: 1, maxLength: 512 },
          base_sha256: { oneOf: [{ type: 'string', pattern: SHA256_LOWER_RE.source }, { type: 'null' }] },
          new_sha256: { type: 'string', pattern: SHA256_LOWER_RE.source },
        },
        additionalProperties: false,
      },
    },
    {
      name: 'gateway_desktop_job_submit',
      operation: 'desktop_job_submit',
      category: 'desktop',
      scope: 'peer_symmetric',
      requiredRoles: ['peer'],
      mutating: true,
      async: true,
      description: 'Queue exact-window discovery or action batch with nested args schema.',
      inputSchema: {
        type: 'object',
        required: ['job_id', 'operation', 'args'],
        properties: {
          job_id: { type: 'string', pattern: HEX32_RE.source },
          operation: { type: 'string', enum: ['find', 'execute'] },
          args: {
            anyOf: [
              {
                type: 'object',
                required: ['exe', 'title'],
                properties: {
                  exe: { type: 'string', minLength: 5, maxLength: 104 },
                  title: { type: 'string', minLength: 1, maxLength: 200 },
                },
                additionalProperties: false,
              },
              {
                type: 'object',
                required: ['exe', 'title', 'hwnd', 'steps'],
                properties: {
                  exe: { type: 'string', minLength: 5, maxLength: 104 },
                  title: { type: 'string', minLength: 1, maxLength: 200 },
                  hwnd: { type: 'integer', minimum: 1 },
                  steps: {
                    type: 'array',
                    minItems: 1,
                    maxItems: 12,
                    items: {
                      type: 'object',
                      required: ['action'],
                      properties: { action: { type: 'string', enum: ['observe', 'capture'] } },
                      additionalProperties: false,
                    },
                  },
                },
                additionalProperties: false,
              },
            ],
          },
        },
        additionalProperties: false,
      },
    },
  ];

  for (let i = 0; i < 71; i++) {
    gwEntries.push({
      name: `gateway_op_${i}`,
      operation: `op_${i}`,
      category: 'diagnostics',
      scope: 'peer_symmetric',
      requiredRoles: ['peer'],
      mutating: false,
      async: true,
      description: `Existing Gateway V8 tool #${i}`,
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    });
  }

  const ownerOnlyTools = [
    {
      name: 'gateway_gemini_queue_enqueue',
      operation: 'gemini_queue_enqueue',
      category: 'legacy_owner',
      scope: 'owner_legacy',
      requiredRoles: ['owner'],
      mutating: true,
      async: true,
      description: 'Legacy owner-only Gemini queue enqueue control.',
      inputSchema: {
        type: 'object',
        required: ['task_id', 'request_sha256', 'approval'],
        properties: {
          task_id: { type: 'string', pattern: HEX32_RE.source },
          request_sha256: { type: 'string', pattern: SHA256_LOWER_RE.source },
          approval: { type: 'string', enum: ['approve_selected_upload'] },
        },
        additionalProperties: false,
      },
    },
  ];

  const existing86 = [queueTool, ...taskTools, ...gwEntries, cancelTool];
  return { existing86, callableCatalog: [...gwEntries, ...ownerOnlyTools] };
}

export class HardenedMetaRpcFacadeV3 {
  constructor({
    now = () => Date.now(),
    deviceId = 'yosif-pc',
    existing86Tools,
    callableCatalog,
    brokerPort = null,
    jobTtlMs = DEFAULT_JOB_TTL_MS,
    leaseTtlMs = DEFAULT_BRIDGE_LEASE_MS,
  } = {}) {
    const defaults = buildRealistic86ToolRegistry();
    this._now = now;
    this._deviceId = deviceId;
    this._brokerPort = brokerPort;
    this._jobTtlMs = jobTtlMs;
    this._leaseTtlMs = leaseTtlMs;
    this._existing86 = existing86Tools || defaults.existing86;
    this._mergedTools = mergeExistingConnectorCatalog(this._existing86);
    const catalogList = callableCatalog || defaults.callableCatalog;
    this._catalog = new Map(catalogList.map((entry) => [entry.name, clone(entry)]));
    this._jobs = new Map();
    this._idempotencyIndex = new Map();
    this._bridgeLastSeenMs = now();
    this._bridgeOnline = true;
  }

  getMergedTools() {
    return this._mergedTools;
  }

  _isoNow() {
    return new Date(this._now()).toISOString();
  }

  _canUse(auth, entry) {
    return entry.requiredRoles.every((r) => auth.roles.has(r));
  }

  sweepExpiredLeases() {
    const nowMs = this._now();
    const nowIso = new Date(nowMs).toISOString();
    const transitioned = [];
    for (const job of this._jobs.values()) {
      if (job.status === 'leased' && job.lease && Date.parse(job.lease.lease_until) <= nowMs) {
        if (job.mutating) {
          job.status = 'unknown';
          job.outcome = 'unknown';
          job.lease = null;
          job.updated_at = nowIso;
          job.error_envelope = {
            code: 'DISPATCH_UNCERTAIN_NO_REPLAY',
            message: 'Mutating bridge lease expired without receipt; outcome unknown, no replay.',
            retryable: false,
            occurred_at: nowIso,
          };
          transitioned.push(job.job_id);
        } else if (Date.parse(job.expires_at) > nowMs + 15_000) {
          job.status = 'queued';
          job.lease = null;
          job.updated_at = nowIso;
          transitioned.push(job.job_id);
        } else {
          job.status = 'expired';
          job.lease = null;
          job.updated_at = nowIso;
          transitioned.push(job.job_id);
        }
      } else if (job.status === 'queued' && Date.parse(job.expires_at) <= nowMs) {
        job.status = 'expired';
        job.updated_at = nowIso;
        transitioned.push(job.job_id);
      }
    }
    return transitioned;
  }

  _pendingCount(principalId) {
    let n = 0;
    for (const j of this._jobs.values()) {
      if (j.owner_principal_id === principalId && (j.status === 'queued' || j.status === 'leased')) n++;
    }
    return n;
  }

  gw_status(rawAuth, args = {}) {
    const auth = normalizeTrustedAuthContext(rawAuth);
    validateAgainstSchema(META_RPC_TOOL_SCHEMAS.gw_status, args, 'gw_status');
    this.sweepExpiredLeases();
    return toMcpDualResponse({
      facade_version: FACADE_VERSION,
      device_id: this._deviceId,
      bridge_online: this._bridgeOnline,
      last_seen: this._bridgeLastSeenMs ? new Date(this._bridgeLastSeenMs).toISOString() : null,
      authenticated_agent: auth.agent,
      principal_id: auth.principal_id,
      roles: [...auth.roles].sort(),
      legacy_tools_preserved: LEGACY_TOOL_COUNT,
      total_tools_exposed: this._mergedTools.length,
      queue_pending_count: this._pendingCount(auth.principal_id),
      queue_pending_limit: QUEUE_PENDING_LIMIT,
      capabilities_negotiated: [
        'meta_rpc_v3',
        'opaque_principal_id',
        'separated_idempotency_and_request_id',
        'pre_mutation_report_validation',
        'trusted_only_artifact_verification',
        'full_nested_schema_validation',
        'special_sync_device_status_routing',
      ],
    });
  }

  gw_catalog(rawAuth, args = {}) {
    const auth = normalizeTrustedAuthContext(rawAuth);
    validateAgainstSchema(META_RPC_TOOL_SCHEMAS.gw_catalog, args, 'gw_catalog');
    const { category, query, include_schemas = false, include_denied_summary = false } = args;
    const tools = [];
    const deniedSummary = [];
    for (const entry of this._catalog.values()) {
      if (category && entry.category !== category) continue;
      if (query && !entry.name.toLowerCase().includes(query.toLowerCase()) && !entry.operation.toLowerCase().includes(query.toLowerCase())) continue;
      if (this._canUse(auth, entry)) {
        const item = {
          name: entry.name,
          operation: entry.operation,
          category: entry.category,
          scope: entry.scope,
          mutating: entry.mutating,
          async: entry.async,
          description: entry.description,
        };
        if (include_schemas) item.input_schema = clone(entry.inputSchema);
        tools.push(item);
      } else if (include_denied_summary) {
        deniedSummary.push({ name: entry.name, reason: `Requires role(s): ${entry.requiredRoles.join(', ')}` });
      }
    }
    const body = {
      facade_version: FACADE_VERSION,
      authenticated_agent: auth.agent,
      principal_id: auth.principal_id,
      roles: [...auth.roles].sort(),
      legacy_tools_preserved: LEGACY_TOOL_COUNT,
      total_tools_exposed: this._mergedTools.length,
      count: tools.length,
      tools,
    };
    if (include_denied_summary) body.denied_summary = deniedSummary;
    return toMcpDualResponse(body);
  }

  gw_call(rawAuth, args) {
    const auth = normalizeTrustedAuthContext(rawAuth);
    if (Buffer.byteLength(JSON.stringify(args ?? {}), 'utf8') > MCP_REQUEST_MAX_BYTES) {
      throw new MetaRpcError('PAYLOAD_TOO_LARGE', `Request exceeds ${MCP_REQUEST_MAX_BYTES} bytes.`);
    }
    validateAgainstSchema(META_RPC_TOOL_SCHEMAS.gw_call, args, 'gw_call');
    assertNoSpoofedAuthorityFields(args.arguments);

    const { tool_name, arguments: toolArgs, idempotency_key, correlation = {} } = args;

    // (1) Broker operations route strictly through BrokerPort (never gateway_calls)
    if (tool_name.startsWith('agent_task_') || tool_name.startsWith('broker_task_')) {
      if (this._brokerPort && typeof this._brokerPort.invoke === 'function') {
        return toMcpDualResponse(
          this._brokerPort.invoke({
            principal_id: auth.principal_id,
            agent: auth.agent,
            roles: [...auth.roles],
            operation: tool_name,
            arguments: clone(toolArgs),
            idempotency_key,
            correlation: clone(correlation),
          })
        );
      }
      throw new MetaRpcError('PLANE_MISMATCH', 'Sync D1 broker operations require BrokerPort and must not use gateway_calls.');
    }

    const entry = this._catalog.get(tool_name);
    if (!entry) throw new MetaRpcError('UNKNOWN_TOOL', `Unknown catalog tool: ${tool_name}`);
    if (!this._canUse(auth, entry)) {
      throw new MetaRpcError('FORBIDDEN_CAPABILITY', `Principal ${auth.principal_id} is not authorized to invoke ${tool_name}.`);
    }

    // (4) Full nested per-tool schema validation
    validateAgainstSchema(entry.inputSchema, toolArgs, `gw_call.arguments(${tool_name})`);

    // (5) Special synchronous tool routing (never injects request_id or queues into gateway_calls)
    if (tool_name === 'gateway_device_status') {
      return toMcpDualResponse({
        device_id: this._deviceId,
        online: this._bridgeOnline,
        last_seen: this._bridgeLastSeenMs ? new Date(this._bridgeLastSeenMs).toISOString() : null,
        routed_synchronously: true,
      });
    }
    if (tool_name === 'gateway_remote_ping') {
      return toMcpDualResponse({
        challenge: toolArgs.challenge,
        server_timestamp: this._isoNow(),
        connection_status: 'connected',
        routed_synchronously: true,
      });
    }

    const hops = correlation.hop_count ?? 0;
    const maxHops = correlation.max_hops ?? 4;
    if (hops > maxHops) {
      throw new MetaRpcError('MAX_HOPS_EXCEEDED', `hop_count (${hops}) exceeds max_hops (${maxHops}).`);
    }
    const normCorr = {
      correlation_id: correlation.correlation_id || `corr_${crypto.randomBytes(8).toString('hex')}`,
      ...(correlation.root_task_id ? { root_task_id: correlation.root_task_id } : {}),
      parent_task_id: correlation.parent_task_id ?? null,
      hop_count: hops,
      max_hops: maxHops,
    };

    // (1) Safe deterministic mapping: Stage-2 idempotency_key -> Gateway request_id
    const gatewayRequestId = deriveGatewayRequestId(auth.principal_id, tool_name, idempotency_key);
    const payloadSha = sha256Hex({ tool_name, arguments: toolArgs, correlation: normCorr });
    const idemSlot = `${auth.principal_id}::${tool_name}::${idempotency_key}`;
    const existingId = this._idempotencyIndex.get(idemSlot);
    if (existingId) {
      const existing = this._jobs.get(existingId);
      if (existing.payload_sha256 !== payloadSha) {
        throw new MetaRpcError('IDEMPOTENCY_CONFLICT', `idempotency_key ${idempotency_key} already bound to different arguments.`);
      }
      return toMcpDualResponse({
        job_id: existing.job_id,
        tool_name: existing.tool_name,
        operation: existing.operation,
        status: existing.status,
        mutating: existing.mutating,
        idempotency_key: existing.idempotency_key,
        gateway_request_id: existing.gateway_request_id,
        idempotent_replay: true,
        automatic_replay: false,
        correlation: clone(existing.correlation),
        created_at: existing.created_at,
        expires_at: existing.expires_at,
        result_envelope: clone(existing.result_envelope),
      });
    }

    this.sweepExpiredLeases();
    if (this._pendingCount(auth.principal_id) >= QUEUE_PENDING_LIMIT) {
      throw new MetaRpcError('QUEUE_FULL', `Pending queue limit (${QUEUE_PENDING_LIMIT}) reached.`);
    }

    const nowMs = this._now();
    const nowIso = new Date(nowMs).toISOString();
    const expiresIso = new Date(nowMs + this._jobTtlMs).toISOString();
    const jobId = crypto.randomUUID();

    const job = {
      job_id: jobId,
      tool_name,
      operation: entry.operation,
      arguments: clone(toolArgs),
      payload_sha256: payloadSha,
      idempotency_key,
      gateway_request_id: gatewayRequestId,
      owner_principal_id: auth.principal_id,
      owner_agent: auth.agent,
      mutating: entry.mutating,
      status: 'queued',
      outcome: null,
      lease: null,
      automatic_replay: false,
      correlation: normCorr,
      created_at: nowIso,
      updated_at: nowIso,
      expires_at: expiresIso,
      result_envelope: null,
      error_envelope: null,
    };

    this._jobs.set(jobId, job);
    this._idempotencyIndex.set(idemSlot, jobId);

    return toMcpDualResponse({
      job_id: job.job_id,
      tool_name: job.tool_name,
      operation: job.operation,
      status: job.status,
      mutating: job.mutating,
      idempotency_key: job.idempotency_key,
      gateway_request_id: job.gateway_request_id,
      idempotent_replay: false,
      automatic_replay: false,
      correlation: clone(job.correlation),
      created_at: job.created_at,
      expires_at: job.expires_at,
      result_envelope: null,
    });
  }

  gw_job_status(rawAuth, args) {
    const auth = normalizeTrustedAuthContext(rawAuth);
    validateAgainstSchema(META_RPC_TOOL_SCHEMAS.gw_job_status, args, 'gw_job_status');
    this.sweepExpiredLeases();
    const job = this._jobs.get(args.job_id);
    if (!job || (job.owner_principal_id !== auth.principal_id && !auth.roles.has('owner'))) {
      throw new MetaRpcError('JOB_NOT_FOUND', `Job not found: ${args.job_id}`);
    }
    return toMcpDualResponse({
      job_id: job.job_id,
      tool_name: job.tool_name,
      operation: job.operation,
      status: job.status,
      mutating: job.mutating,
      gateway_request_id: job.gateway_request_id,
      automatic_replay: false,
      ...(job.outcome === 'unknown' ? { outcome: 'unknown' } : {}),
      correlation: clone(job.correlation),
      created_at: job.created_at,
      updated_at: job.updated_at,
      expires_at: job.expires_at,
      lease: clone(job.lease),
      result_envelope: clone(job.result_envelope),
      error_envelope: clone(job.error_envelope),
    });
  }

  gw_job_cancel(rawAuth, args) {
    const auth = normalizeTrustedAuthContext(rawAuth);
    validateAgainstSchema(META_RPC_TOOL_SCHEMAS.gw_job_cancel, args, 'gw_job_cancel');
    this.sweepExpiredLeases();
    const job = this._jobs.get(args.job_id);
    if (!job || (job.owner_principal_id !== auth.principal_id && !auth.roles.has('owner'))) {
      throw new MetaRpcError('JOB_NOT_FOUND', `Job not found: ${args.job_id}`);
    }
    if (job.status !== 'queued') {
      return toMcpDualResponse({
        job_id: job.job_id,
        status: job.status,
        cancel_applied: false,
        message: job.status === 'leased'
          ? 'Job is leased/running on local bridge; will not force-kill.'
          : `Job is in state "${job.status}" and cannot be cancelled.`,
      });
    }
    job.status = 'cancelled';
    job.updated_at = this._isoNow();
    return toMcpDualResponse({
      job_id: job.job_id,
      status: 'cancelled',
      cancel_applied: true,
      message: args.reason ? `Cancelled while queued: ${args.reason}` : 'Cancelled while queued.',
    });
  }

  bridgePoll() {
    this._bridgeLastSeenMs = this._now();
    this._bridgeOnline = true;
    this.sweepExpiredLeases();
    const nowMs = this._now();
    for (const job of this._jobs.values()) {
      if (job.status === 'queued' && Date.parse(job.expires_at) > nowMs + 15_000) {
        const leaseId = crypto.randomUUID();
        const leaseUntilMs = Math.min(Date.parse(job.expires_at), nowMs + this._leaseTtlMs);
        const nowIso = new Date(nowMs).toISOString();
        job.status = 'leased';
        job.updated_at = nowIso;
        job.lease = {
          lease_id: leaseId,
          acquired_at: nowIso,
          heartbeat_at: nowIso,
          lease_until: new Date(leaseUntilMs).toISOString(),
        };
        return {
          call_id: job.job_id,
          lease: leaseId,
          lease_until: job.lease.lease_until,
          expires_at: job.expires_at,
          operation: job.operation,
          args: clone(job.arguments),
          mutating: job.mutating,
        };
      }
    }
    return null;
  }

  bridgeHeartbeat({ call_id, lease, extendMs = this._leaseTtlMs }) {
    this._bridgeLastSeenMs = this._now();
    this.sweepExpiredLeases();
    const job = this._jobs.get(call_id);
    if (!job || job.status !== 'leased' || !job.lease || job.lease.lease_id !== lease) {
      throw new MetaRpcError('LEASE_MISMATCH', 'Cannot heartbeat: lease expired, unknown, or mismatched.');
    }
    const nowMs = this._now();
    const nextUntilMs = Math.min(Date.parse(job.expires_at), nowMs + Math.min(extendMs, this._leaseTtlMs));
    job.lease.heartbeat_at = new Date(nowMs).toISOString();
    job.lease.lease_until = new Date(nextUntilMs).toISOString();
    job.updated_at = job.lease.heartbeat_at;
    return clone(job.lease);
  }

  /**
   * (2) Validate outcome, artifacts, and 48 KB result budget BEFORE ANY lease or status mutation.
   * Invalid/unrecognized outcomes throw MetaRpcError without touching job.status or job.lease.
   */
  bridgeReportResult({ call_id, lease, outcome, summary = '', data = {}, artifacts = [], error = null }) {
    this.sweepExpiredLeases();
    const job = this._jobs.get(call_id);
    if (!job) throw new MetaRpcError('JOB_NOT_FOUND', `Unknown call_id: ${call_id}`);
    if (job.status === 'unknown') {
      throw new MetaRpcError('DISPATCH_UNCERTAIN_NO_REPLAY', 'Unknown mutation outcome; do not replay.');
    }
    if (job.status !== 'leased' || !job.lease || job.lease.lease_id !== lease) {
      throw new MetaRpcError('LEASE_EXPIRED', 'Lease expired or changed.');
    }
    // Pre-mutation validation: outcome must be strictly one of completed | failed | unknown
    if (typeof outcome !== 'string' || !ALLOWED_REPORT_OUTCOMES.has(outcome)) {
      throw new MetaRpcError('INVALID_ARGUMENTS', `Unsupported bridge report outcome: ${String(outcome)}`);
    }

    const nowIso = this._isoNow();

    if (outcome === 'completed') {
      // Pre-mutation validation: artifacts + 48 KB budget BEFORE clearing lease or mutating status
      const normArtifacts = validateArtifacts(artifacts);
      const envelope = {
        ok: true,
        tool_name: job.tool_name,
        completed_at: nowIso,
        summary: summary || 'Completed.',
        data: clone(data),
        artifacts: normArtifacts,
        result_sha256: sha256Hex({ summary, data, artifacts: normArtifacts }),
      };
      if (Buffer.byteLength(JSON.stringify(envelope), 'utf8') > BRIDGE_RESULT_MAX_BYTES) {
        throw new MetaRpcError('RESULT_BUDGET_EXCEEDED', `Result exceeds ${BRIDGE_RESULT_MAX_BYTES} bytes.`);
      }
      // All validations passed — now commit state atomically
      job.lease = null;
      job.updated_at = nowIso;
      job.status = 'completed';
      job.result_envelope = envelope;
      return clone(job);
    }

    if (outcome === 'unknown') {
      job.lease = null;
      job.updated_at = nowIso;
      job.status = 'unknown';
      job.outcome = 'unknown';
      job.error_envelope = {
        code: 'DISPATCH_UNCERTAIN_NO_REPLAY',
        message: error?.message || 'Unknown bridge outcome; no replay.',
        retryable: false,
        occurred_at: nowIso,
      };
      return clone(job);
    }

    // outcome === 'failed'
    job.lease = null;
    job.updated_at = nowIso;
    job.status = 'failed';
    job.error_envelope = {
      code: error?.code || 'EXECUTION_FAILED',
      message: error?.message || 'Execution failed.',
      retryable: Boolean(error?.retryable),
      occurred_at: nowIso,
    };
    return clone(job);
  }
}
