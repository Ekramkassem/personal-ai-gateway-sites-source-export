import { EdgeBroker, EdgeBrokerError, canonicalizePrincipal } from './edge_broker.mjs';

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
  'UNKNOWN_TOOL',
  'IDENTITY_SPOOF_REJECTED',
  'INVALID_ARGUMENTS',
  'SCHEMA_VALIDATION_FAILED',
  'PLANE_MISMATCH',
  'MAX_HOPS_EXCEEDED',
  'IDEMPOTENCY_CONFLICT',
  'QUEUE_FULL',
  'JOB_NOT_FOUND',
  'JOB_NOT_CANCELLABLE',
  'LEASE_EXPIRED',
  'LEASE_MISMATCH',
  'DISPATCH_UNCERTAIN_NO_REPLAY',
  'RESULT_BUDGET_EXCEEDED',
  'PAYLOAD_TOO_LARGE',
  'EXECUTION_FAILED',
]));

const STATIC_ERROR_CODE_MAP = Object.freeze({
  UNAUTHORIZED: 'UNAUTHENTICATED',
  FORBIDDEN_CROSS_PEER: 'FORBIDDEN_CAPABILITY',
  FORBIDDEN_ROLE: 'FORBIDDEN_CAPABILITY',
  IDENTITY_SPOOF_REJECTED: 'IDENTITY_SPOOF_REJECTED',
  WRONG_TARGET_AGENT: 'FORBIDDEN_CAPABILITY',
  IDEMPOTENCY_CONFLICT: 'IDEMPOTENCY_CONFLICT',
  RESULT_CONFLICT: 'IDEMPOTENCY_CONFLICT',
  MAX_HOPS_EXCEEDED: 'MAX_HOPS_EXCEEDED',
  NOT_FOUND: 'JOB_NOT_FOUND',
  INVALID_PARENT_TASK: 'JOB_NOT_FOUND',
  INVALID_REQUEST: 'INVALID_ARGUMENTS',
  INVALID_IDEMPOTENCY_KEY: 'INVALID_ARGUMENTS',
  INVALID_MAX_HOPS: 'INVALID_ARGUMENTS',
  INVALID_MAX_ATTEMPTS: 'INVALID_ARGUMENTS',
  INVALID_DISPATCH_OUTCOME: 'INVALID_ARGUMENTS',
  INVALID_RECONCILE_TARGET: 'INVALID_ARGUMENTS',
  INVALID_CLEANUP_STATUS: 'INVALID_ARGUMENTS',
  RECEIPT_REQUIRED: 'INVALID_ARGUMENTS',
  DISPATCH_ID_MISMATCH: 'INVALID_ARGUMENTS',
  INVALID_TRANSITION: 'EXECUTION_FAILED',
  TERMINAL_IMMUTABLE: 'EXECUTION_FAILED',
  DISPATCH_UNCERTAIN_NO_REPLAY: 'DISPATCH_UNCERTAIN_NO_REPLAY',
  CLAIM_CONFLICT: 'EXECUTION_FAILED',
  STALE_REVISION: 'EXECUTION_FAILED',
  MAX_ATTEMPTS_EXCEEDED: 'EXECUTION_FAILED',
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
    };
  }
  return {
    code: 'EXECUTION_FAILED',
    message: 'Unexpected broker error.',
    retryable: true,
    occurred_at: occurredAt,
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

  async claimTask(auth, taskId, opts) {
    const principal = canonicalizePrincipal(auth);
    return sanitizeTask(await this.broker.claimTask(auth, taskId, opts), principal.principal_id);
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
