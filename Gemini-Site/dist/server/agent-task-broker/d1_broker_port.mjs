import { EdgeBroker, EdgeBrokerError, LOCAL_GNE_SQL, canonicalizePrincipal } from './edge_broker.mjs';

/**
 * Proposal-only D1-backed BrokerPort adapter for Gemini's Meta-RPC Worker facade.
 *
 * Adapts `EdgeBroker` + parameterized D1 SQLite queries to the `brokerPort`
 * contract expected by `createConnectorMetaRpcAdapter({ bridgePort, brokerPort })`:
 * - `getStatusSummary(principalId)`
 * - `createTask(auth, req)`
 * - `getTask(auth, taskId)`
 * - `beginDispatch(auth, taskId, adapterId, opts)`
 * - `recordDispatchOutcome(auth, taskId, opts)`
 * - `reconcileDispatch(auth, taskId, opts)`
 * - `claimTask(auth, taskId, opts)`
 * - `heartbeat(auth, taskId, leaseToken, opts)`
 * - `submitResult(auth, taskId, opts)`
 * - `failTask(auth, taskId, opts)`
 * - `cancelTask(auth, taskId, reason, opts)`
 * - `recordCleanupReceipt(auth, taskId, opts)`
 *
 * Known `node:sqlite` vs Cloudflare D1 batch semantics:
 * - `node:sqlite` tests run `BEGIN IMMEDIATE ... COMMIT` synchronously inside `batch()`.
 * - Live Cloudflare D1 `batch()` executes statements in order without rolling back
 *   subsequent statements when a conditional `UPDATE` affects 0 rows; `EdgeBroker`
 *   guards every side-effect `INSERT`/`UPDATE` with `revision` + `last_mutation_token`.
 */

const RETRYABLE_CODES = new Set(['STALE_REVISION', 'CLAIM_CONFLICT', 'CONFLICT']);

export const META_RPC_ERROR_ENUM = Object.freeze(new Set([
  'UNAUTHENTICATED',
  'FORBIDDEN_CAPABILITY',
  'IDENTITY_SPOOF_REJECTED',
  'DISPATCH_UNCERTAIN_NO_REPLAY',
  'LEASE_EXPIRED',
  'LEASE_MISMATCH',
  'IDEMPOTENCY_CONFLICT',
  'RESULT_CONFLICT',
  'MAX_HOPS_EXCEEDED',
  'MAX_ATTEMPTS_EXCEEDED',
  'JOB_NOT_FOUND',
  'INVALID_REQUEST',
  'INVALID_IDEMPOTENCY_KEY',
  'INVALID_TRANSITION',
  'CLAIM_CONFLICT',
  'STALE_REVISION',
  'TERMINAL_IMMUTABLE',
  'EXECUTION_FAILED',
]));

const STATIC_ERROR_CODE_MAP = Object.freeze({
  UNAUTHORIZED: 'UNAUTHENTICATED',
  FORBIDDEN_CROSS_PEER: 'FORBIDDEN_CAPABILITY',
  FORBIDDEN_ROLE: 'FORBIDDEN_CAPABILITY',
  WRONG_TARGET_AGENT: 'FORBIDDEN_CAPABILITY',
  IDENTITY_SPOOF_REJECTED: 'IDENTITY_SPOOF_REJECTED',
  DISPATCH_UNCERTAIN_NO_REPLAY: 'DISPATCH_UNCERTAIN_NO_REPLAY',
  IDEMPOTENCY_CONFLICT: 'IDEMPOTENCY_CONFLICT',
  RESULT_CONFLICT: 'RESULT_CONFLICT',
  MAX_HOPS_EXCEEDED: 'MAX_HOPS_EXCEEDED',
  MAX_ATTEMPTS_EXCEEDED: 'MAX_ATTEMPTS_EXCEEDED',
  NOT_FOUND: 'JOB_NOT_FOUND',
  INVALID_PARENT_TASK: 'JOB_NOT_FOUND',
  INVALID_REQUEST: 'INVALID_REQUEST',
  INVALID_IDEMPOTENCY_KEY: 'INVALID_IDEMPOTENCY_KEY',
  INVALID_MAX_HOPS: 'INVALID_REQUEST',
  INVALID_MAX_ATTEMPTS: 'INVALID_REQUEST',
  INVALID_DISPATCH_OUTCOME: 'INVALID_REQUEST',
  INVALID_RECONCILE_TARGET: 'INVALID_REQUEST',
  INVALID_CLEANUP_STATUS: 'INVALID_REQUEST',
  RECEIPT_REQUIRED: 'INVALID_REQUEST',
  INVALID_TRANSITION: 'INVALID_TRANSITION',
  TERMINAL_IMMUTABLE: 'TERMINAL_IMMUTABLE',
  CLAIM_CONFLICT: 'CLAIM_CONFLICT',
  STALE_REVISION: 'STALE_REVISION',
});

export function mapEdgeBrokerErrorCode(err) {
  if (!(err instanceof EdgeBrokerError)) {
    return 'EXECUTION_FAILED';
  }
  if (err.code === 'INVALID_LEASE') {
    return /expired/i.test(err.message) ? 'LEASE_EXPIRED' : 'LEASE_MISMATCH';
  }
  return STATIC_ERROR_CODE_MAP[err.code] ?? 'EXECUTION_FAILED';
}

/**
 * Maps any broker or unexpected error to the Meta-RPC v2 `errorEnvelope` shape:
 * `{ code, message, retryable, occurred_at }` (`additionalProperties: false`).
 * Never leaks stack traces, SQL text, or HTTP status fields.
 */
export function toMetaRpcErrorEnvelope(err, { now = () => Date.now() } = {}) {
  const occurredAt = new Date(now()).toISOString();
  if (err instanceof EdgeBrokerError) {
    return {
      code: mapEdgeBrokerErrorCode(err),
      message: err.message,
      retryable: RETRYABLE_CODES.has(err.code) || err.status >= 500,
      occurred_at: occurredAt,
      details: { broker_code: err.code },
    };
  }
  return {
    code: 'EXECUTION_FAILED',
    message: 'Unexpected broker error.',
    retryable: true,
    occurred_at: occurredAt,
  };
}

function toIsoOrNull(value) {
  if (typeof value === 'number' && Number.isFinite(value)) return new Date(value).toISOString();
  if (typeof value === 'string' && Number.isFinite(Date.parse(value))) return new Date(value).toISOString();
  return null;
}

function parseJsonOrNull(raw, fallback = null) {
  if (typeof raw !== 'string' || !raw) return fallback;
  try {
    return JSON.parse(raw);
  } catch {
    return fallback;
  }
}

export function hydrateWireTask(row, artifacts = [], callerPrincipalId = null) {
  if (!row) return null;
  const isLeaseOwner = Boolean(callerPrincipalId && row.lease_owner_principal === callerPrincipalId);
  const lease = row.lease_owner_agent
    ? {
        lease_token: isLeaseOwner ? row.lease_token : null,
        owner_agent: row.lease_owner_agent,
        owner_principal_id: row.lease_owner_principal,
        acquired_at: toIsoOrNull(row.lease_acquired_at),
        heartbeat_at: toIsoOrNull(row.heartbeat_at),
        expires_at: toIsoOrNull(row.lease_expires_at),
      }
    : null;
  const parsedContext = parseJsonOrNull(row.context_json, {});
  const payload = parsedContext && typeof parsedContext === 'object' &&
    !Array.isArray(parsedContext) && Object.hasOwn(parsedContext, 'payload')
    ? parsedContext.payload
    : parsedContext;
  const rawResult = parseJsonOrNull(row.result_envelope_json, null);
  const resultEnvelope = rawResult
    ? {
        ok: true,
        result_idempotency_key: row.result_idempotency_key ?? null,
        completed_at: toIsoOrNull(rawResult.submitted_at),
        submitted_by: rawResult.submitted_by ?? null,
        summary: rawResult.summary ?? '',
        data: rawResult.payload ?? rawResult.data ?? {},
        artifacts: Array.isArray(rawResult.artifacts) ? rawResult.artifacts : [],
        result_sha256: row.result_sha256 ?? null,
      }
    : null;
  const rawError = parseJsonOrNull(row.error_envelope_json, null);
  const errorEnvelope = rawError
    ? {
        code: rawError.code ?? 'EXECUTION_FAILED',
        message: rawError.message ?? 'Task failed.',
        retryable: Boolean(rawError.retryable),
        occurred_at: toIsoOrNull(rawError.occurred_at ?? rawError.failed_at ?? rawError.created_at),
        ...(rawError.details ? { details: rawError.details } : {}),
      }
    : null;

  return {
    task_id: row.task_id,
    idempotency_key: row.idempotency_key,
    request_sha256: row.request_sha256,
    correlation_id: row.correlation_id,
    root_task_id: row.root_task_id,
    parent_task_id: row.parent_task_id,
    hop_count: row.hop_count,
    max_hops: row.max_hops,
    revision: row.revision,
    source_agent: row.source_agent,
    target_agent: row.target_agent,
    authenticated_principal_id: row.authenticated_principal_id ?? null,
    local_gne: parsedContext?.local_gne === true,
    state: row.state,
    instructions: row.instructions,
    payload,
    lease,
    heartbeat_at: toIsoOrNull(row.heartbeat_at),
    attempts: row.attempts,
    max_attempts: row.max_attempts,
    dispatch_id: row.dispatch_id ?? null,
    dispatch_receipt: parseJsonOrNull(row.dispatch_receipt_json, null),
    dispatch_deadline_at: toIsoOrNull(row.dispatch_deadline_at),
    claim_deadline_at: toIsoOrNull(row.claim_deadline_at),
    result_idempotency_key: row.result_idempotency_key ?? null,
    result_sha256: row.result_sha256 ?? null,
    result_envelope: resultEnvelope,
    error_envelope: errorEnvelope,
    cleanup_state: row.cleanup_state ?? 'none',
    cleanup_receipts: parseJsonOrNull(row.cleanup_receipts_json, []),
    artifacts: artifacts.map((a) => ({
      direction: a.direction,
      path: a.path,
      sha256: a.sha256,
      size_bytes: a.size_bytes,
      media_type: a.media_type ?? null,
    })),
    created_at: toIsoOrNull(row.created_at),
    updated_at: toIsoOrNull(row.updated_at),
  };
}
function sanitizeTask(row, callerPrincipalId = null) {
  if (!row) return null;
  const {
    last_mutation_token,
    authenticated_principal_json,
    queue_hash,
    ...safe
  } = row;
  if (!callerPrincipalId || safe.lease_owner_principal !== callerPrincipalId) {
    safe.lease_token = null;
  }
  return safe;
}

export class D1BrokerPort {
  constructor(db, { now = () => Date.now() } = {}) {
    this.db = db;
    this.broker = new EdgeBroker(db, { now });
  }

  async getStatusSummary(principalId) {
    if (typeof principalId !== 'string' || !principalId.trim()) {
      throw new EdgeBrokerError('UNAUTHORIZED', 'Authenticated principal_id required.', 401);
    }
    const res = await this.db
      .prepare(
        `SELECT state, COUNT(*) AS cnt
         FROM agent_tasks
         WHERE authenticated_principal_id = ?
         GROUP BY state`
      )
      .bind(principalId.trim())
      .all();
    const counts = {};
    for (const row of res.results || []) {
      counts[row.state] = row.cnt;
    }
    return {
      principal_id: principalId.trim(),
      counts_by_state: counts,
    };
  }

  async getTask(auth, taskId) {
    const principal = canonicalizePrincipal(auth);
    const task = await this.broker._getTask(taskId);
    this.broker._requireParticipant(principal, task);
    return sanitizeTask(task, principal.principal_id);
  }

  async createTask(auth, req) {
    const principal = canonicalizePrincipal(auth);
    const res = await this.broker.createTask(auth, req);
    return { ...res, task: sanitizeTask(res.task, principal.principal_id) };
  }

  async beginDispatch(auth, taskId, adapterId, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.beginDispatch(auth, taskId, adapterId, opts), principal.principal_id);
  }

  async recordDispatchOutcome(auth, taskId, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.recordDispatchOutcome(auth, taskId, opts), principal.principal_id);
  }

  async reconcileDispatch(auth, taskId, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.reconcileDispatch(auth, taskId, opts), principal.principal_id);
  }

  async recoverTasks(auth) {
    const principal = canonicalizePrincipal(auth);
    await this.broker.sweepExpiredLeases();
    const rows = await this.db.prepare(
      `SELECT task_id, state, lease_owner_agent, lease_owner_principal, lease_expires_at, updated_at
       FROM agent_tasks
       WHERE target_agent = ? AND (
         state IN ('waiting_for_agent', 'claimed', 'running', 'awaiting_result', 'stalled')
         OR (state = 'queued' AND ${LOCAL_GNE_SQL} AND attempts < max_attempts))
       ORDER BY updated_at DESC LIMIT 100`
    ).bind(principal.agent_id).all();
    const now = this.broker.now();
    return (rows.results ?? []).map((row) => {
      const leaseActive = Number.isFinite(row.lease_expires_at) && row.lease_expires_at > now;
      const leaseOwnedHere = leaseActive &&
        row.lease_owner_agent === principal.agent_id &&
        row.lease_owner_principal === principal.principal_id;
      return {
        task_id: row.task_id,
        state: row.state,
        lease_active: leaseActive,
        recommended_action: leaseOwnedHere
          ? 'resume_with_heartbeat'
          : leaseActive ? 'wait_for_lease_owner' : 'claim_without_redispatch',
        updated_at: new Date(row.updated_at).toISOString(),
      };
    });
  }

  async claimTask(auth, taskId, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.claimTask(auth, taskId, opts), principal.principal_id);
  }

  async startRunning(auth, taskId, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.startRunning(auth, taskId, opts), principal.principal_id);
  }

  async sweepExpiredLeases() {
    return this.broker.sweepExpiredLeases();
  }

  async heartbeat(auth, taskId, leaseToken, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.heartbeat(auth, taskId, leaseToken, opts), principal.principal_id);
  }

  async submitResult(auth, taskId, opts) {
    const principal = canonicalizePrincipal(auth);
    const res = await this.broker.submitResult(auth, taskId, opts);
    return { ...res, task: sanitizeTask(res.task, principal.principal_id) };
  }

  async failTask(auth, taskId, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.failTask(auth, taskId, opts), principal.principal_id);
  }

  async cancelTask(auth, taskId, reason, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.cancelTask(auth, taskId, reason, opts), principal.principal_id);
  }

  async recordCleanupReceipt(auth, taskId, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.recordCleanupReceipt(auth, taskId, opts), principal.principal_id);
  }
}
