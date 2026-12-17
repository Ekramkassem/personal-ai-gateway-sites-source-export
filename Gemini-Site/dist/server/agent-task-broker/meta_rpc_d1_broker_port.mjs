import { D1BrokerPort, hydrateWireTask } from './d1_broker_port.mjs';
import { EdgeBrokerError } from './edge_broker.mjs';

const AGENTS = new Set(['chatgpt', 'gemini']);
const ROLES = new Set(['peer', 'owner']);
const PRINCIPAL_RE = /^prin_[0-9a-f]{32}$/;
const TASK_ID_RE = /^[0-9a-f]{32}$/;
const IDEMPOTENCY_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const SHA256_RE = /^[0-9a-f]{64}$/;
const CORRELATION_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const FORBIDDEN_ARGUMENT_KEYS = new Set([
  'authenticated_principal', 'authenticated_principal_id', 'authenticated_principal_json', 'requester_principal_id',
  'principal_id', 'agent', 'agent_id', 'roles', 'role',
  'source_agent', 'actor', 'owner_agent', 'run_id', 'queue_hash', 'device_id',
]);

const ERROR_MAP = Object.freeze({
  UNAUTHORIZED: 'UNAUTHENTICATED',
  FORBIDDEN_CROSS_PEER: 'FORBIDDEN_CAPABILITY',
  FORBIDDEN_ROLE: 'FORBIDDEN_CAPABILITY',
  WRONG_TARGET_AGENT: 'FORBIDDEN_CAPABILITY',
  IDENTITY_SPOOF_REJECTED: 'IDENTITY_SPOOF_REJECTED',
  IDEMPOTENCY_CONFLICT: 'IDEMPOTENCY_CONFLICT',
  RESULT_CONFLICT: 'IDEMPOTENCY_CONFLICT',
  MAX_HOPS_EXCEEDED: 'MAX_HOPS_EXCEEDED',
  NOT_FOUND: 'JOB_NOT_FOUND',
  INVALID_PARENT_TASK: 'JOB_NOT_FOUND',
  INVALID_LEASE: 'LEASE_MISMATCH',
  DISPATCH_UNCERTAIN_NO_REPLAY: 'DISPATCH_UNCERTAIN_NO_REPLAY',
  INVALID_IDEMPOTENCY_KEY: 'INVALID_ARGUMENTS',
  INVALID_REQUEST: 'INVALID_ARGUMENTS',
  INVALID_MAX_HOPS: 'INVALID_ARGUMENTS',
  INVALID_MAX_ATTEMPTS: 'INVALID_ARGUMENTS',
  INVALID_DISPATCH_OUTCOME: 'INVALID_ARGUMENTS',
  INVALID_RECONCILE_TARGET: 'INVALID_ARGUMENTS',
  INVALID_CLEANUP_STATUS: 'INVALID_ARGUMENTS',
  RECEIPT_REQUIRED: 'INVALID_ARGUMENTS',
  DISPATCH_ID_MISMATCH: 'INVALID_ARGUMENTS',
});

function fail(code, message, status = 400) {
  throw new EdgeBrokerError(code, message, status);
}

function containsForbiddenContextField(value, depth = 0) {
  if (depth > 32 || !value || typeof value !== 'object') return false;
  if (Array.isArray(value)) {
    return value.some((item) => containsForbiddenContextField(item, depth + 1));
  }
  return Object.keys(value).some(
    (k) => FORBIDDEN_ARGUMENT_KEYS.has(k) || containsForbiddenContextField(value[k], depth + 1)
  );
}

function object(value, label) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    fail('INVALID_REQUEST', `${label} must be an object.`);
  }
  return value;
}

function requiredString(value, label, max = 512) {
  if (typeof value !== 'string' || !value.trim() || value.length > max) {
    fail('INVALID_REQUEST', `${label} must be a non-empty string up to ${max} characters.`);
  }
  return value.trim();
}

function taskIdFrom(args) {
  const id = requiredString(args.task_id, 'task_id', 32);
  if (!TASK_ID_RE.test(id)) fail('INVALID_REQUEST', 'task_id must be 32 lowercase hexadecimal characters.');
  return id;
}

function validateArtifacts(value, label = 'artifacts') {
  if (value === undefined) return [];
  if (!Array.isArray(value) || value.length > 64) {
    fail('INVALID_REQUEST', `${label} must be an array containing at most 64 items.`);
  }
  return value.map((item, index) => {
    object(item, `${label}[${index}]`);
    const unexpected = Object.keys(item).find((key) => !['path', 'sha256', 'size_bytes', 'media_type'].includes(key));
    if (unexpected) fail('INVALID_REQUEST', `${label}[${index}] contains unsupported field: ${unexpected}.`);
    const path = requiredString(item.path, `${label}[${index}].path`, 512);
    const pathParts = path.split('/');
    if (
      path.startsWith('/') ||
      path.includes(String.fromCharCode(92)) ||
      /^[A-Za-z]:/.test(path) ||
      pathParts.some((part) => !part || part === '.' || part === '..')
    ) {
      fail('INVALID_REQUEST', `${label}[${index}].path must be a safe relative path.`);
    }
    if (typeof item.sha256 !== 'string' || !SHA256_RE.test(item.sha256)) {
      fail('INVALID_REQUEST', `${label}[${index}].sha256 must be lowercase SHA-256.`);
    }
    const size = item.size_bytes ?? 0;
    if (!Number.isSafeInteger(size) || size < 0) {
      fail('INVALID_REQUEST', `${label}[${index}].size_bytes must be a non-negative safe integer.`);
    }
    if (item.media_type !== undefined && (typeof item.media_type !== 'string' || item.media_type.length > 128)) {
      fail('INVALID_REQUEST', `${label}[${index}].media_type must be a string up to 128 characters.`);
    }
    return {
      path,
      sha256: item.sha256,
      size_bytes: size,
      ...(item.media_type !== undefined ? { media_type: item.media_type } : {}),
    };
  });
}

function principalFromRequest(req, authMethodForAgent) {
  const principalId = requiredString(req.principalId, 'principalId', 64);
  if (!PRINCIPAL_RE.test(principalId)) fail('UNAUTHORIZED', 'Opaque principalId is invalid.', 401);
  if (!AGENTS.has(req.agent)) fail('UNAUTHORIZED', 'Authenticated agent is unsupported.', 401);
  if (!Array.isArray(req.roles) || !req.roles.every((r) => typeof r === 'string' && ROLES.has(r))) {
    fail('UNAUTHORIZED', 'Authenticated roles must contain only peer or owner.', 401);
  }
  const roles = new Set(req.roles);
  if (![...roles].some((r) => ROLES.has(r))) fail('FORBIDDEN_ROLE', 'A peer or owner role is required.', 403);
  const role = roles.has('owner') ? 'owner' : 'peer';
  return {
    principal_id: principalId,
    agent_id: req.agent,
    role,
    auth_method: authMethodForAgent(req.agent),
  };
}

function normalizeBrokerError(err) {
  const rawCode = typeof err?.code === 'string' ? err.code : 'EXECUTION_FAILED';
  const code = rawCode === 'INVALID_LEASE'
    ? (/expired/i.test(String(err?.message ?? '')) ? 'LEASE_EXPIRED' : 'LEASE_MISMATCH')
    : ERROR_MAP[rawCode] ?? (
      ['STALE_REVISION', 'CLAIM_CONFLICT', 'CONFLICT', 'INVALID_TRANSITION', 'TERMINAL_IMMUTABLE', 'MAX_ATTEMPTS_EXCEEDED'].includes(rawCode)
        ? 'EXECUTION_FAILED'
        : rawCode
    );
  const retryable = Boolean(
    err?.retryable ??
    (err?.status >= 500 || ['STALE_REVISION', 'CLAIM_CONFLICT', 'CONFLICT'].includes(rawCode))
  );
  const message = typeof err?.message === 'string' ? err.message.slice(0, 2000) : 'Broker operation failed.';
  return Object.assign(new Error(message), { code, retryable, status: err?.status });
}

/**
 * Adapter implementing the v3 Worker BrokerPort contract on top of the D1BrokerPort.
 *
 * The Worker supplies only a server-derived opaque principal ID, authenticated agent,
 * and trusted roles. Caller arguments never supply identity or authorization fields.
 * This adapter remains proposal-only until the D1 migration and Worker binding are approved.
 */
export class MetaRpcD1BrokerPort extends D1BrokerPort {
  constructor(db, {
    now = () => Date.now(),
    authMethodForAgent = (agent) => agent === 'gemini' ? 'connector_token' : 'mcp_oauth',
  } = {}) {
    super(db, { now });
    this.authMethodForAgent = authMethodForAgent;
  }

  async _hydrateTaskResult(result, principalId) {
    if (Array.isArray(result)) return result;
    const row = result?.task ?? result;
    if (!row || typeof row !== 'object' || !TASK_ID_RE.test(row.task_id ?? '') || typeof row.context_json !== 'string') {
      return result;
    }
    const artifacts = await this.db.prepare(
      'SELECT direction,path,sha256,size_bytes,media_type FROM agent_task_artifacts WHERE task_id=? ORDER BY direction,path'
    ).bind(row.task_id).all();
    const wire = hydrateWireTask(row, artifacts.results ?? [], principalId);
    return result?.task ? { ...result, task: wire } : wire;
  }
  async invoke(request, { localGne = false } = {}) {
    try {
      const req = object(request, 'BrokerPort request');
      const requestKeys = new Set(['principalId', 'agent', 'roles', 'toolName', 'args', 'idempotencyKey', 'correlation']);
      const unexpectedRequestKey = Object.keys(req).find((key) => !requestKeys.has(key));
      if (unexpectedRequestKey) fail('INVALID_REQUEST', `Unexpected BrokerPort request field: ${unexpectedRequestKey}.`);
      const auth = principalFromRequest(req, this.authMethodForAgent);
      const args = object(req.args ?? {}, 'arguments');
      const spoofed = Object.keys(args).find((key) => FORBIDDEN_ARGUMENT_KEYS.has(key));
      if (spoofed) fail('IDENTITY_SPOOF_REJECTED', `Caller-supplied identity field is forbidden: ${spoofed}`, 403);

      const toolName = requiredString(req.toolName, 'toolName', 128);
      const operation = toolName.startsWith('broker_task_')
        ? `agent_task_${toolName.slice('broker_task_'.length)}`
        : toolName;
      if (operation === 'agent_task_get') {
        fail('UNKNOWN_TOOL', `Legacy broker operation is not supported: ${toolName}. Use agent_task_status.`, 404);
      }
      const idempotencyKey = requiredString(req.idempotencyKey, 'idempotencyKey', 128);
      if (!IDEMPOTENCY_RE.test(idempotencyKey)) fail('INVALID_IDEMPOTENCY_KEY', 'Invalid Stage-2 idempotencyKey.');
      const correlation = object(req.correlation ?? {}, 'correlation');
      const correlationKeys = new Set(['correlation_id', 'root_task_id', 'parent_task_id', 'hop_count', 'max_hops']);
      const unexpectedCorrelationKey = Object.keys(correlation).find((key) => !correlationKeys.has(key));
      if (unexpectedCorrelationKey) fail('INVALID_REQUEST', `Unexpected correlation field: ${unexpectedCorrelationKey}.`);
      if (correlation.correlation_id !== undefined && (typeof correlation.correlation_id !== 'string' || !CORRELATION_RE.test(correlation.correlation_id))) {
        fail('INVALID_REQUEST', 'correlation_id must match ^[A-Za-z0-9._:-]{1,128}$.');
      }
      if (correlation.root_task_id !== undefined && !TASK_ID_RE.test(correlation.root_task_id)) {
        fail('INVALID_PARENT_TASK', 'root_task_id must be 32 lowercase hexadecimal characters.');
      }
      if (correlation.parent_task_id !== undefined && correlation.parent_task_id !== null && !TASK_ID_RE.test(correlation.parent_task_id)) {
        fail('INVALID_PARENT_TASK', 'parent_task_id must be null or 32 lowercase hexadecimal characters.');
      }
      if (correlation.hop_count !== undefined && (!Number.isSafeInteger(correlation.hop_count) || correlation.hop_count < 0 || correlation.hop_count > 8)) {
        fail('INVALID_REQUEST', 'hop_count must be an integer between 0 and 8.');
      }
      if (correlation.max_hops !== undefined && (!Number.isSafeInteger(correlation.max_hops) || correlation.max_hops < 1 || correlation.max_hops > 8)) {
        fail('INVALID_MAX_HOPS', 'max_hops must be an integer between 1 and 8.');
      }

      let result;
      switch (operation) {
        case 'agent_task_create': {
          const targetAgent = requiredString(args.target_agent, 'target_agent', 16);
          if (!AGENTS.has(targetAgent) || targetAgent === auth.agent_id) {
            fail('INVALID_REQUEST', 'target_agent must be the other supported peer.');
          }
          const instructions = requiredString(args.instructions, 'instructions', 16384);
          const context = args.context ?? {};
          object(context, 'context');
          if (Object.hasOwn(context, 'local_gne') || containsForbiddenContextField(context)) {
            fail('IDENTITY_SPOOF_REJECTED', 'Reserved task context field.', 403);
          }
          const argParent = args.parent_task_id ?? null;
          const corrParent = correlation.parent_task_id ?? null;
          if (argParent && corrParent && argParent !== corrParent) {
            fail('INVALID_REQUEST', 'parent_task_id conflicts with correlation.parent_task_id.');
          }
          const parentTaskId = corrParent || argParent || null;
          if (parentTaskId !== null && !TASK_ID_RE.test(parentTaskId)) {
            fail('INVALID_PARENT_TASK', 'parent_task_id must be 32 lowercase hexadecimal characters.');
          }
          if (correlation.root_task_id !== undefined && !parentTaskId) {
            fail('INVALID_REQUEST', 'root_task_id requires a verified parent_task_id.');
          }
          if (correlation.hop_count !== undefined && !parentTaskId && correlation.hop_count !== 0) {
            fail('INVALID_REQUEST', 'A root task must have hop_count=0.');
          }
          if (parentTaskId) {
            const parent = await this.getTask(auth, parentTaskId);
            if (correlation.root_task_id !== undefined && correlation.root_task_id !== parent.root_task_id) {
              fail('INVALID_PARENT_TASK', 'correlation.root_task_id does not match the stored parent task.');
            }
            if (correlation.hop_count !== undefined && correlation.hop_count !== parent.hop_count + 1) {
              fail('INVALID_PARENT_TASK', 'correlation.hop_count does not match the stored parent task.');
            }
          }
          const maxHops = correlation.max_hops ?? args.max_hops ?? 4;
          if (!Number.isSafeInteger(maxHops) || maxHops < 1 || maxHops > 8) {
            fail('INVALID_MAX_HOPS', 'max_hops must be an integer between 1 and 8.');
          }
          const correlationId = correlation.correlation_id ?? args.correlation_id;
          if (correlationId !== undefined && (typeof correlationId !== 'string' || !CORRELATION_RE.test(correlationId))) {
            fail('INVALID_REQUEST', 'correlation_id must match ^[A-Za-z0-9._:-]{1,128}$.');
          }
          const maxAttempts = args.max_attempts ?? 3;
          if (!Number.isSafeInteger(maxAttempts) || maxAttempts < 1 || maxAttempts > 10) {
            fail('INVALID_MAX_ATTEMPTS', 'max_attempts must be an integer between 1 and 10.');
          }
          result = await this.createTask(auth, {
            idempotency_key: idempotencyKey,
            target_agent: targetAgent,
            instructions,
            context: localGne ? { ...context, local_gne: true } : context,
            parent_task_id: parentTaskId,
            max_hops: maxHops,
            max_attempts: maxAttempts,
            ...(correlationId ? { correlation_id: correlationId } : {}),
            artifacts: validateArtifacts(args.artifacts),
          });
          break;
        }

        case 'agent_task_dispatch': {
          const id = taskIdFrom(args);
          if (args.outcome !== undefined) {
            if (!['ack', 'acknowledged', 'uncertain', 'failed'].includes(args.outcome)) {
              fail('INVALID_DISPATCH_OUTCOME', 'outcome must be ack, acknowledged, uncertain, or failed.');
            }
            const dispatchId = requiredString(args.dispatch_id, 'dispatch_id', 32);
            const activeTask = await this.getTask(auth, id);
            if (activeTask.dispatch_id !== dispatchId) {
              fail('DISPATCH_ID_MISMATCH', 'dispatch_id does not match the active dispatch attempt.', 409);
            }
            result = await this.recordDispatchOutcome(auth, id, {
              dispatch_id: dispatchId,
              outcome: args.outcome === 'acknowledged' ? 'ack' : args.outcome,
              details: args.details ?? null,
              ...(args.expected_revision !== undefined ? { expected_revision: args.expected_revision } : {}),
            });
          } else {
            const task = await this.getTask(auth, id);
            const adapterId = requiredString(args.adapter_id ?? `${task.target_agent}-adapter`, 'adapter_id', 128);
            result = await this.beginDispatch(auth, id, adapterId, {
              ...(args.expected_revision !== undefined ? { expected_revision: args.expected_revision } : {}),
            });
          }
          break;
        }

        case 'agent_task_claim': {
          const id = taskIdFrom(args);
          const leaseTtlMs = args.lease_ttl_ms ?? 300_000;
          if (!Number.isSafeInteger(leaseTtlMs) || leaseTtlMs < 1000 || leaseTtlMs > 3_600_000) {
            fail('INVALID_REQUEST', 'lease_ttl_ms must be between 1000 and 3600000.');
          }
          result = await this.claimTask(auth, id, { leaseTtlMs });
          break;
        }

        case 'agent_task_heartbeat': {
          const id = taskIdFrom(args);
          const leaseToken = requiredString(args.lease_token, 'lease_token', 32);
          if (!TASK_ID_RE.test(leaseToken)) fail('INVALID_LEASE', 'lease_token must be 32 lowercase hexadecimal characters.', 409);
          const extendMs = args.extend_ms ?? 300_000;
          if (!Number.isSafeInteger(extendMs) || extendMs < 1000 || extendMs > 3_600_000) {
            fail('INVALID_REQUEST', 'extend_ms must be between 1000 and 3600000.');
          }
          result = await this.heartbeat(auth, id, leaseToken, { extendMs });
          break;
        }

        case 'agent_task_submit_result': {
          const id = taskIdFrom(args);
          const leaseToken = requiredString(args.lease_token, 'lease_token', 32);
          const resultKey = requiredString(args.result_idempotency_key, 'result_idempotency_key', 128);
          const summary = requiredString(args.summary, 'summary', 4000);
          const payload = args.payload ?? {};
          object(payload, 'payload');
          result = await this.submitResult(auth, id, {
            lease_token: leaseToken,
            result_idempotency_key: resultKey,
            summary,
            payload,
            artifacts: validateArtifacts(args.artifacts),
          });
          break;
        }

        case 'agent_task_fail': {
          const id = taskIdFrom(args);
          const leaseToken = requiredString(args.lease_token, 'lease_token', 32);
          result = await this.failTask(auth, id, {
            lease_token: leaseToken,
            code: args.code ?? 'EXECUTION_FAILED',
            message: args.message ?? 'Task failed.',
            details: args.details ?? null,
          });
          break;
        }

        case 'agent_task_cancel': {
          const id = taskIdFrom(args);
          const reason = args.reason === undefined ? 'Cancelled by caller.' : requiredString(args.reason, 'reason', 512);
          result = await this.cancelTask(auth, id, reason);
          break;
        }

        case 'agent_task_status': {
          result = await this.getTask(auth, taskIdFrom(args));
          break;
        }

        case 'agent_task_reconcile': {
          const id = taskIdFrom(args);
          const targetState = requiredString(args.target_state, 'target_state', 32);
          const receipt = object(args.receipt, 'receipt');
          result = await this.reconcileDispatch(auth, id, {
            target_state: targetState,
            receipt,
            ...(args.expected_revision !== undefined ? { expected_revision: args.expected_revision } : {}),
          });
          break;
        }

        case 'agent_task_recover': {
          result = await this.recoverTasks(auth);
          break;
        }

        default:
          fail('UNKNOWN_TOOL', `Unsupported Stage-2 broker operation: ${toolName}.`, 404);
      }

      result = await this._hydrateTaskResult(result, auth.principal_id);
      return { ok: true, plane: 'd1_broker_port', operation: toolName, result };
    } catch (err) {
      throw normalizeBrokerError(err);
    }
  }
}
