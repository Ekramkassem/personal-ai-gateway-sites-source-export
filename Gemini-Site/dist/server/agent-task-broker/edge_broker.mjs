import crypto from 'node:crypto';

// This marker is added only by the local GNE facade, never by ordinary task creation.
export const CANONICAL_GNE_TOOLS = Object.freeze(new Set([
  'gne_host_capabilities',
  'gne_fs_read',
  'gne_fs_read_multi',
  'gne_fs_write',
  'gne_fs_edit_block',
  'gne_fs_undo',
  'gne_fs_list',
  'gne_fs_stat',
  'gne_fs_move',
  'gne_search_start',
  'gne_search_read',
  'gne_search_stop',
  'gne_term_start',
  'gne_term_interact',
  'gne_term_read',
  'gne_term_list',
  'gne_term_terminate',
  'gne_process_list',
  'gne_process_kill',
]));

const CANONICAL_GNE_SQL_LIST = [...CANONICAL_GNE_TOOLS].map((t) => `'${t}'`).join(', ');

export const LOCAL_GNE_SQL = `json_valid(context_json) = 1
  AND json_type(context_json, '$.local_gne') = 'true'
  AND json_extract(context_json, '$.payload.operation') IN (${CANONICAL_GNE_SQL_LIST})
  AND instructions = ('gw_call:' || json_extract(context_json, '$.payload.operation'))`;

export const TERMINAL_STATES = new Set(['completed', 'failed', 'cancelled']);
export const DEFAULT_LEASE_TTL_MS = 300_000;
export const DEFAULT_DISPATCH_DEADLINE_MS = 60_000;
export const DEFAULT_CLAIM_DEADLINE_MS = 300_000;
export const DEFAULT_MAX_HOPS = 4;
export const HARD_MAX_HOPS = 8;
export const IDEMPOTENCY_KEY_REGEX = /^[A-Za-z0-9._:-]{1,128}$/;

/**
 * @typedef {Object} Principal
 * @property {string} principal_id
 * @property {string} agent_id
 * @property {string} role
 * @property {string} auth_method
 *
 * @typedef {Object} LeaseInfo
 * @property {string} lease_token
 * @property {string} lease_owner_agent
 * @property {string} lease_owner_principal
 * @property {number} lease_acquired_at
 * @property {number} lease_expires_at
 *
 * @typedef {Object} HeartbeatInfo
 * @property {number} heartbeat_at
 * @property {number} lease_expires_at
 *
 * @typedef {Object} DispatchReceipt
 * @property {string} dispatch_id
 * @property {string} adapter_id
 * @property {'sending'|'ack'|'uncertain'|'failed'|'reconciled'} status
 * @property {number} dispatched_at
 * @property {string} [receipt_id]
 * @property {number} [checked_at]
 * @property {unknown} [details]
 *
 * @typedef {Object} ArtifactRef
 * @property {string} path
 * @property {string} sha256
 * @property {number} [size_bytes]
 * @property {string|null} [media_type]
 *
 * @typedef {Object} ResultEnvelope
 * @property {string} summary
 * @property {Record<string, unknown>} payload
 * @property {ArtifactRef[]} artifacts
 * @property {string} submitted_by
 * @property {number} submitted_at
 *
 * @typedef {Object} ErrorEnvelope
 * @property {string} code
 * @property {string} message
 * @property {unknown} details
 * @property {string} failed_by
 * @property {number} failed_at
 *
 * @typedef {Object} CleanupReceipt
 * @property {string} cleanup_id
 * @property {string} target_agent
 * @property {'pending'|'completed'|'failed'} status
 * @property {number} recorded_at
 * @property {string} recorded_by
 * @property {unknown} [details]
 */

export class EdgeBrokerError extends Error {
  constructor(code, message, status = 400) {
    super(message);
    this.name = 'EdgeBrokerError';
    this.code = code;
    this.status = status;
  }
}

export function hexId() {
  return crypto.randomBytes(16).toString('hex');
}

function escapeAscii(str) {
  return str.replace(/[\u007f-\uffff]/g, (ch) => `\\u${ch.charCodeAt(0).toString(16).padStart(4, '0')}`);
}

/**
 * Deterministic JSON serialization with sorted keys and ensure_ascii=true.
 * Matches Python json.dumps(..., sort_keys=True, separators=(',', ':'), ensure_ascii=True).
 */
export function canonicalJson(value) {
  if (value === null || typeof value !== 'object') {
    return escapeAscii(JSON.stringify(value));
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalJson(item === undefined ? null : item)).join(',')}]`;
  }
  const keys = Object.keys(value)
    .filter((k) => value[k] !== undefined)
    .sort();
  const entries = keys.map((k) => `${escapeAscii(JSON.stringify(k))}:${canonicalJson(value[k])}`);
  return `{${entries.join(',')}}`;
}

export function sha256Hex(value) {
  const raw = typeof value === 'string' ? escapeAscii(value) : canonicalJson(value);
  return crypto.createHash('sha256').update(raw, 'utf8').digest('hex');
}

export function canonicalizePrincipal(auth) {
  if (!auth || typeof auth !== 'object') {
    throw new EdgeBrokerError('UNAUTHORIZED', 'Trusted authContext required.', 401);
  }
  const { principal_id, agent_id, role, auth_method } = auth;
  if (
    typeof principal_id !== 'string' || !principal_id.trim() ||
    typeof agent_id !== 'string' || !agent_id.trim() ||
    typeof role !== 'string' || !role.trim() ||
    typeof auth_method !== 'string' || !auth_method.trim()
  ) {
    throw new EdgeBrokerError(
      'UNAUTHORIZED',
      'Canonical principal {principal_id, agent_id, role, auth_method} required.',
      401
    );
  }
  return {
    principal_id: principal_id.trim(),
    agent_id: agent_id.trim(),
    role: role.trim(),
    auth_method: auth_method.trim(),
  };
}

const SHA256_RE = /^[0-9a-f]{64}$/;
const ARTIFACT_PATH_RE = /^(?!\/)(?!.*\.\.)(?!.*\\)(?![A-Za-z]:).{1,512}$/;

function validateArtifacts(artifacts) {
  if (!Array.isArray(artifacts)) {
    throw new EdgeBrokerError('INVALID_REQUEST', 'artifacts must be an array.', 400);
  }
  if (artifacts.length > 64) {
    throw new EdgeBrokerError('INVALID_REQUEST', 'Maximum 64 artifacts allowed.', 400);
  }
  return artifacts.map((art) => {
    if (!art || typeof art !== 'object' || Array.isArray(art)) {
      throw new EdgeBrokerError('INVALID_REQUEST', 'Each artifact must be an object.', 400);
    }
    if (typeof art.path !== 'string' || !ARTIFACT_PATH_RE.test(art.path)) {
      throw new EdgeBrokerError('INVALID_REQUEST', `Invalid artifact path: ${String(art.path)}.`, 400);
    }
    if (typeof art.sha256 !== 'string' || !SHA256_RE.test(art.sha256)) {
      throw new EdgeBrokerError('INVALID_REQUEST', `Invalid artifact sha256 for ${art.path}.`, 400);
    }
    const sizeBytes = art.size_bytes ?? 0;
    if (!Number.isInteger(sizeBytes) || sizeBytes < 0) {
      throw new EdgeBrokerError('INVALID_REQUEST', `Invalid artifact size_bytes for ${art.path}.`, 400);
    }
    return {
      path: art.path,
      sha256: art.sha256,
      size_bytes: sizeBytes,
      media_type: art.media_type ?? null,
    };
  });
}

function validateIdempotencyKey(key, fieldName = 'idempotency_key') {
  if (typeof key !== 'string' || !IDEMPOTENCY_KEY_REGEX.test(key)) {
    throw new EdgeBrokerError(
      'INVALID_IDEMPOTENCY_KEY',
      `${fieldName} must match ^[A-Za-z0-9._:-]{1,128}$.`,
      400
    );
  }
}

export class EdgeBroker {
  constructor(db, { now = () => Date.now() } = {}) {
    this.db = db;
    this.now = now;
  }

  _requireParticipant(principal, task) {
    const isParticipant =
      principal.agent_id === task.source_agent ||
      principal.agent_id === task.target_agent ||
      principal.role === 'system' ||
      principal.role === 'owner';
    if (!isParticipant) {
      throw new EdgeBrokerError(
        'FORBIDDEN_CROSS_PEER',
        `Agent ${principal.agent_id} is not a participant of task ${task.task_id}.`,
        403
      );
    }
  }

  _requireLease(principal, task, leaseToken, ts) {
    if (
      !leaseToken ||
      task.lease_token !== leaseToken ||
      task.lease_owner_principal !== principal.principal_id ||
      task.lease_owner_agent !== principal.agent_id ||
      !Number.isFinite(task.lease_expires_at) ||
      task.lease_expires_at <= ts
    ) {
      throw new EdgeBrokerError('INVALID_LEASE', 'Active lease owned by caller required.', 409);
    }
  }

  _checkExpectedRevision(task, expectedRevision) {
    if (expectedRevision !== undefined && task.revision !== expectedRevision) {
      throw new EdgeBrokerError(
        'STALE_REVISION',
        `Expected revision ${expectedRevision}, got ${task.revision}.`,
        409
      );
    }
  }

  async createTask(auth, req) {
    const principal = canonicalizePrincipal(auth);
    if (req.source_agent !== undefined && req.source_agent !== principal.agent_id) {
      throw new EdgeBrokerError('IDENTITY_SPOOF_REJECTED', 'source_agent mismatch.', 403);
    }
    const {
      idempotency_key,
      target_agent,
      instructions,
      context = {},
      parent_task_id = null,
      max_hops = DEFAULT_MAX_HOPS,
      max_attempts = 3,
      correlation_id = hexId(),
      artifacts = [],
      dispatch_deadline_ms = DEFAULT_DISPATCH_DEADLINE_MS,
      claim_deadline_ms = DEFAULT_CLAIM_DEADLINE_MS,
    } = req;

    validateIdempotencyKey(idempotency_key, 'idempotency_key');
    if (!target_agent || !instructions?.trim()) {
      throw new EdgeBrokerError('INVALID_REQUEST', 'idempotency_key, target_agent, instructions required.');
    }
    const normalizedArtifacts = validateArtifacts(artifacts);
    if (!Number.isInteger(max_hops) || max_hops < 1 || max_hops > HARD_MAX_HOPS) {
      throw new EdgeBrokerError('INVALID_MAX_HOPS', `max_hops must be 1..${HARD_MAX_HOPS}.`);
    }
    if (!Number.isInteger(max_attempts) || max_attempts < 1 || max_attempts > 10) {
      throw new EdgeBrokerError('INVALID_MAX_ATTEMPTS', 'max_attempts must be 1..10.');
    }

    let rootTaskId = null;
    let hopCount = 0;
    let effectiveMaxHops = max_hops;

    if (parent_task_id) {
      const parent = await this.db
        .prepare('SELECT root_task_id, hop_count, max_hops FROM agent_tasks WHERE task_id = ?')
        .bind(parent_task_id)
        .first();
      if (!parent) throw new EdgeBrokerError('INVALID_PARENT_TASK', 'Parent task not found.', 404);
      rootTaskId = parent.root_task_id;
      hopCount = parent.hop_count + 1;
      effectiveMaxHops = Math.min(parent.max_hops, max_hops);
      if (hopCount > effectiveMaxHops) {
        throw new EdgeBrokerError('MAX_HOPS_EXCEEDED', `hop_count ${hopCount} > ${effectiveMaxHops}.`, 409);
      }
    }

    const requestSha = sha256Hex({
      target_agent,
      instructions,
      context,
      parent_task_id,
      max_hops: effectiveMaxHops,
      artifacts: normalizedArtifacts,
    });
    const existing = await this.db
      .prepare('SELECT * FROM agent_tasks WHERE authenticated_principal_id = ? AND idempotency_key = ?')
      .bind(principal.principal_id, idempotency_key)
      .first();
    if (existing) {
      if (existing.request_sha256 !== requestSha) {
        throw new EdgeBrokerError('IDEMPOTENCY_CONFLICT', 'idempotency_key reused with different payload.', 409);
      }
      return { task: existing, deduplicated: true };
    }

    const taskId = hexId();
    rootTaskId = rootTaskId || taskId;
    const ts = this.now();
    const dispatchDeadlineAt = ts + dispatch_deadline_ms;
    const claimDeadlineAt = ts + claim_deadline_ms;

    const stmts = [
      this.db
        .prepare(
          `INSERT INTO agent_tasks (
            task_id, authenticated_principal_id, idempotency_key, request_sha256, correlation_id, root_task_id, parent_task_id,
            hop_count, max_hops, revision, source_agent, target_agent, authenticated_principal_json,
            state, instructions, context_json, max_attempts, dispatch_deadline_at, claim_deadline_at,
            cleanup_state, cleanup_receipts_json, created_at, updated_at
          ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, 'none', '[]', ?, ?)`
        )
        .bind(
          taskId, principal.principal_id, idempotency_key, requestSha, correlation_id, rootTaskId, parent_task_id,
          hopCount, effectiveMaxHops, principal.agent_id, target_agent, canonicalJson(principal),
          instructions, canonicalJson(context), max_attempts, dispatchDeadlineAt, claimDeadlineAt, ts, ts
        ),
      this.db
        .prepare(
          `INSERT INTO agent_task_events (event_id, task_id, event_type, actor_principal, from_state, to_state, detail_json, created_at)
           VALUES (?, ?, 'task.created', ?, NULL, 'queued', ?, ?)`
        )
        .bind(hexId(), taskId, principal.principal_id, canonicalJson({ target_agent }), ts),
      this.db
        .prepare(
          `INSERT OR IGNORE INTO agent_wake_events (wake_id, task_id, target_agent, event_type, payload_json, status, created_at, updated_at)
           VALUES (?, ?, ?, 'task.queued', ?, 'pending', ?, ?)`
        )
        .bind(hexId(), taskId, target_agent, canonicalJson({ task_id: taskId, correlation_id }), ts, ts),
    ];

    for (const art of normalizedArtifacts) {
      stmts.push(
        this.db
          .prepare(
            `INSERT INTO agent_task_artifacts (artifact_id, task_id, direction, path, sha256, size_bytes, media_type, created_at)
             VALUES (?, ?, 'input', ?, ?, ?, ?, ?)`
          )
          .bind(hexId(), taskId, art.path, art.sha256, art.size_bytes, art.media_type, ts)
      );
    }

    try {
      await this.db.batch(stmts);
    } catch (err) {
      if (err?.message?.includes('UNIQUE')) {
        const raced = await this.db
          .prepare('SELECT * FROM agent_tasks WHERE authenticated_principal_id = ? AND idempotency_key = ?')
          .bind(principal.principal_id, idempotency_key)
          .first();
        if (raced) {
          if (raced.request_sha256 !== requestSha) {
            throw new EdgeBrokerError('IDEMPOTENCY_CONFLICT', 'idempotency_key reused with different payload.', 409);
          }
          return { task: raced, deduplicated: true };
        }
      }
      throw err;
    }
    const created = await this.db.prepare('SELECT * FROM agent_tasks WHERE task_id = ?').bind(taskId).first();
    return { task: created, deduplicated: false };
  }

  async beginDispatch(auth, taskId, adapterId, { expected_revision } = {}) {
    const principal = canonicalizePrincipal(auth);
    const task = await this._getTask(taskId);
    this._requireParticipant(principal, task);
    this._checkExpectedRevision(task, expected_revision);

    if (task.state === 'dispatch_uncertain') {
      throw new EdgeBrokerError('DISPATCH_UNCERTAIN_NO_REPLAY', 'Cannot replay dispatch_uncertain task.', 409);
    }
    let parsedContext = null;
    try {
      parsedContext = JSON.parse(task.context_json);
    } catch {
      parsedContext = null;
    }
    if (task.state !== 'queued' || parsedContext?.local_gne === true) {
      throw new EdgeBrokerError('INVALID_TRANSITION', `Cannot dispatch from ${task.state}.`, 409);
    }
    if (task.attempts >= task.max_attempts) {
      throw new EdgeBrokerError('MAX_ATTEMPTS_EXCEEDED', 'Max dispatch attempts reached.', 409);
    }
    const ts = this.now();
    const dispatchId = hexId();
    const receipt = { dispatch_id: dispatchId, adapter_id: adapterId, status: 'sending', dispatched_at: ts };
    const res = await this.db
      .prepare(
        `UPDATE agent_tasks
         SET state = 'dispatching', attempts = attempts + 1, dispatch_id = ?, dispatch_receipt_json = ?,
             revision = revision + 1, updated_at = ?
         WHERE task_id = ? AND state = 'queued' AND attempts < max_attempts AND revision = ?`
      )
      .bind(dispatchId, canonicalJson(receipt), ts, taskId, task.revision)
      .run();
    if ((res.meta?.changes ?? res.changes) !== 1) {
      throw new EdgeBrokerError('STALE_REVISION', 'Concurrent state change during beginDispatch.', 409);
    }
    return this._getTask(taskId);
  }

  async recordDispatchOutcome(auth, taskId, { outcome, details = null, expected_revision }) {
    const principal = canonicalizePrincipal(auth);
    const task = await this._getTask(taskId);
    this._requireParticipant(principal, task);
    this._checkExpectedRevision(task, expected_revision);

    if (task.state !== 'dispatching') {
      throw new EdgeBrokerError('INVALID_TRANSITION', `Expected dispatching, got ${task.state}.`, 409);
    }
    if (!['ack', 'uncertain', 'failed'].includes(outcome)) {
      throw new EdgeBrokerError('INVALID_DISPATCH_OUTCOME', `Unsupported dispatch outcome: ${String(outcome)}.`, 400);
    }
    const nextState = outcome === 'ack' ? 'waiting_for_agent' : outcome === 'uncertain' ? 'dispatch_uncertain' : 'failed';
    const ts = this.now();
    const mutationToken = hexId();
    const res = await this.db.batch([
      this.db
        .prepare(
          `UPDATE agent_tasks SET state = ?, revision = revision + 1, last_mutation_token = ?, updated_at = ?
           WHERE task_id = ? AND state = 'dispatching' AND revision = ?`
        )
        .bind(nextState, mutationToken, ts, taskId, task.revision),
      this.db
        .prepare(
          `INSERT INTO agent_task_events (event_id, task_id, event_type, actor_principal, from_state, to_state, detail_json, created_at)
           SELECT ?, task_id, ?, ?, 'dispatching', ?, ?, ?
           FROM agent_tasks WHERE task_id = ? AND state = ? AND revision = ? AND last_mutation_token = ?`
        )
        .bind(hexId(), `dispatch.${outcome}`, principal.principal_id, nextState, canonicalJson({ details }), ts, taskId, nextState, task.revision + 1, mutationToken),
    ]);
    if ((res[0]?.meta?.changes ?? res[0]?.changes) !== 1) {
      throw new EdgeBrokerError('STALE_REVISION', 'Concurrent state change during recordDispatchOutcome.', 409);
    }
    return this._getTask(taskId);
  }

  async reconcileDispatch(auth, taskId, { target_state, receipt, expected_revision }) {
    const principal = canonicalizePrincipal(auth);
    const task = await this._getTask(taskId);
    this._requireParticipant(principal, task);
    this._checkExpectedRevision(task, expected_revision);

    if (task.state !== 'dispatch_uncertain') {
      throw new EdgeBrokerError('INVALID_TRANSITION', 'Only dispatch_uncertain can be reconciled.', 409);
    }
    if (!['waiting_for_agent', 'failed', 'cancelled'].includes(target_state)) {
      throw new EdgeBrokerError('INVALID_RECONCILE_TARGET', `Invalid reconcile target ${target_state}.`, 400);
    }
    if (!receipt || typeof receipt !== 'object' || (!receipt.receipt_id && !receipt.status)) {
      throw new EdgeBrokerError('RECEIPT_REQUIRED', 'Reconciliation requires a valid dispatch receipt.', 400);
    }

    const ts = this.now();
    const mutationToken = hexId();
    const res = await this.db.batch([
      this.db
        .prepare(
          `UPDATE agent_tasks SET state = ?, dispatch_receipt_json = ?, revision = revision + 1, last_mutation_token = ?, updated_at = ?
           WHERE task_id = ? AND state = 'dispatch_uncertain' AND revision = ?`
        )
        .bind(target_state, canonicalJson(receipt), mutationToken, ts, taskId, task.revision),
      this.db
        .prepare(
          `INSERT INTO agent_task_events (event_id, task_id, event_type, actor_principal, from_state, to_state, detail_json, created_at)
           SELECT ?, task_id, 'dispatch.reconciled', ?, 'dispatch_uncertain', ?, ?, ?
           FROM agent_tasks WHERE task_id = ? AND state = ? AND revision = ? AND last_mutation_token = ?`
        )
        .bind(hexId(), principal.principal_id, target_state, canonicalJson({ receipt }), ts, taskId, target_state, task.revision + 1, mutationToken),
    ]);
    if ((res[0]?.meta?.changes ?? res[0]?.changes) !== 1) {
      throw new EdgeBrokerError('STALE_REVISION', 'Concurrent state change during reconcileDispatch.', 409);
    }
    return this._getTask(taskId);
  }

  async claimTask(auth, taskId, { leaseTtlMs = DEFAULT_LEASE_TTL_MS, expected_revision } = {}) {
    const principal = canonicalizePrincipal(auth);
    const task = await this._getTask(taskId);
    this._checkExpectedRevision(task, expected_revision);

    if (task.target_agent !== principal.agent_id) {
      throw new EdgeBrokerError('WRONG_TARGET_AGENT', `Task targets ${task.target_agent}.`, 403);
    }
    const ts = this.now();
    const leaseToken = hexId();
    const mutationToken = hexId();
    const expiresAt = ts + leaseTtlMs;
    const res = await this.db.batch([
      this.db
        .prepare(
          `UPDATE agent_tasks
           SET state = 'claimed', attempts = attempts + CASE WHEN state = 'queued' THEN 1 ELSE 0 END, lease_token = ?, lease_owner_agent = ?, lease_owner_principal = ?,
               lease_acquired_at = ?, lease_expires_at = ?, heartbeat_at = ?, revision = revision + 1, last_mutation_token = ?, updated_at = ?
           WHERE task_id = ? AND target_agent = ? AND (state IN ('waiting_for_agent', 'stalled')
             OR (state = 'queued' AND ${LOCAL_GNE_SQL} AND attempts < max_attempts)) AND revision = ?`
        )
        .bind(leaseToken, principal.agent_id, principal.principal_id, ts, expiresAt, ts, mutationToken, ts, taskId, principal.agent_id, task.revision),
      this.db
        .prepare(
          `INSERT INTO agent_task_events (event_id, task_id, event_type, actor_principal, from_state, to_state, detail_json, created_at)
           SELECT ?, task_id, 'task.claimed', ?, ?, 'claimed', ?, ?
           FROM agent_tasks WHERE task_id = ? AND state = 'claimed' AND lease_token = ? AND revision = ? AND last_mutation_token = ?`
        )
        .bind(hexId(), principal.principal_id, task.state, canonicalJson({ lease_expires_at: expiresAt }), ts, taskId, leaseToken, task.revision + 1, mutationToken),
      this.db.prepare(`UPDATE agent_wake_events SET status = 'acked', updated_at = ?
        WHERE task_id = ? AND status = 'pending' AND event_type = 'task.queued'
        AND EXISTS (SELECT 1 FROM agent_tasks WHERE task_id = ? AND last_mutation_token = ? AND ${LOCAL_GNE_SQL})`)
        .bind(ts, taskId, taskId, mutationToken),
    ]);
    if ((res[0]?.meta?.changes ?? res[0]?.changes) !== 1) {
      throw new EdgeBrokerError('CLAIM_CONFLICT', 'Task already claimed or not claimable.', 409);
    }
    return this._getTask(taskId);
  }

  async startRunning(auth, taskId, { lease_token, expected_revision } = {}) {
    const principal = canonicalizePrincipal(auth);
    const task = await this._getTask(taskId);
    this._checkExpectedRevision(task, expected_revision);

    if (task.state !== 'claimed') {
      throw new EdgeBrokerError('INVALID_TRANSITION', `Cannot startRunning from ${task.state}.`, 409);
    }
    const ts = this.now();
    this._requireLease(principal, task, lease_token, ts);

    const mutationToken = hexId();
    const res = await this.db.batch([
      this.db
        .prepare(
          `UPDATE agent_tasks
           SET state = 'running', revision = revision + 1, last_mutation_token = ?, updated_at = ?
           WHERE task_id = ? AND state = 'claimed' AND lease_token = ?
             AND lease_owner_principal = ? AND lease_owner_agent = ? AND lease_expires_at > ? AND revision = ?`
        )
        .bind(mutationToken, ts, taskId, lease_token, principal.principal_id, principal.agent_id, ts, task.revision),
      this.db
        .prepare(
          `INSERT INTO agent_task_events (event_id, task_id, event_type, actor_principal, from_state, to_state, detail_json, created_at)
           SELECT ?, task_id, 'task.running', ?, 'claimed', 'running', '{}', ?
           FROM agent_tasks WHERE task_id = ? AND state = 'running' AND revision = ? AND last_mutation_token = ?`
        )
        .bind(hexId(), principal.principal_id, ts, taskId, task.revision + 1, mutationToken),
    ]);
    if ((res[0]?.meta?.changes ?? res[0]?.changes) !== 1) {
      throw new EdgeBrokerError('STALE_REVISION', 'Concurrent state change during startRunning.', 409);
    }
    return this._getTask(taskId);
  }

  async heartbeat(auth, taskId, leaseToken, { extendMs = DEFAULT_LEASE_TTL_MS, expected_revision } = {}) {
    const principal = canonicalizePrincipal(auth);
    const task = await this._getTask(taskId);
    this._checkExpectedRevision(task, expected_revision);

    const ts = this.now();
    const res = await this.db
      .prepare(
        `UPDATE agent_tasks SET heartbeat_at = ?, lease_expires_at = ?, revision = revision + 1, updated_at = ?
         WHERE task_id = ? AND lease_token = ? AND lease_owner_principal = ? AND lease_owner_agent = ?
           AND state IN ('claimed', 'running', 'awaiting_result') AND lease_expires_at > ? AND revision = ?`
      )
      .bind(ts, ts + extendMs, ts, taskId, leaseToken, principal.principal_id, principal.agent_id, ts, task.revision)
      .run();
    if ((res.meta?.changes ?? res.changes) !== 1) {
      throw new EdgeBrokerError('INVALID_LEASE', 'Lease expired, invalid, or task terminal.', 409);
    }
    return this._getTask(taskId);
  }

  async sweepExpiredLeases() {
    const ts = this.now();
    const res = await this.db
      .prepare(
        `UPDATE agent_tasks
         SET state = 'stalled', lease_token = NULL, lease_owner_agent = NULL, lease_owner_principal = NULL,
             revision = revision + 1, updated_at = ?
         WHERE state IN ('claimed', 'running', 'awaiting_result') AND lease_expires_at <= ?`
      )
      .bind(ts, ts)
      .run();
    return res.meta?.changes ?? res.changes ?? 0;
  }

  async submitResult(auth, taskId, { lease_token, result_idempotency_key, summary, payload = {}, artifacts = [], expected_revision }) {
    const principal = canonicalizePrincipal(auth);
    validateIdempotencyKey(result_idempotency_key, 'result_idempotency_key');
    if (typeof summary !== 'string' || !summary.trim()) {
      throw new EdgeBrokerError('INVALID_REQUEST', 'Result summary must be a non-empty string.', 400);
    }
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
      throw new EdgeBrokerError('INVALID_REQUEST', 'Result payload must be a plain object.', 400);
    }
    const normalizedArtifacts = validateArtifacts(artifacts);
    const task = await this._getTask(taskId);
    const resultSha = sha256Hex({ result_idempotency_key, summary, payload, artifacts: normalizedArtifacts });

    if (task.state === 'completed') {
      const existingEnv = task.result_envelope_json ? JSON.parse(task.result_envelope_json) : null;
      if (
        task.result_idempotency_key === result_idempotency_key &&
        task.result_sha256 === resultSha &&
        existingEnv?.submitted_by === principal.principal_id
      ) {
        return { task, deduplicated: true };
      }
      throw new EdgeBrokerError('RESULT_CONFLICT', 'Task already completed with different result.', 409);
    }
    if (TERMINAL_STATES.has(task.state)) {
      throw new EdgeBrokerError('TERMINAL_IMMUTABLE', `Task is ${task.state}.`, 409);
    }
    this._checkExpectedRevision(task, expected_revision);

    const ts = this.now();
    this._requireLease(principal, task, lease_token, ts);

    const mutationToken = hexId();
    const envelope = { summary, payload, artifacts, submitted_by: principal.principal_id, submitted_at: ts };
    const stmts = [
      this.db
        .prepare(
          `UPDATE agent_tasks
           SET state = 'completed', lease_token = NULL, lease_owner_agent = NULL, lease_owner_principal = NULL,
               result_idempotency_key = ?, result_sha256 = ?, result_envelope_json = ?,
               revision = revision + 1, last_mutation_token = ?, updated_at = ?
           WHERE task_id = ? AND state IN ('claimed', 'running', 'awaiting_result')
             AND lease_token = ? AND lease_owner_principal = ? AND lease_owner_agent = ?
             AND lease_expires_at > ? AND revision = ?`
        )
        .bind(
          result_idempotency_key,
          resultSha,
          canonicalJson(envelope),
          mutationToken,
          ts,
          taskId,
          lease_token,
          principal.principal_id,
          principal.agent_id,
          ts,
          task.revision
        ),
      this.db
        .prepare(
          `INSERT INTO agent_task_events (event_id, task_id, event_type, actor_principal, from_state, to_state, detail_json, created_at)
           SELECT ?, task_id, 'task.completed', ?, ?, 'completed', ?, ?
           FROM agent_tasks WHERE task_id = ? AND state = 'completed' AND result_idempotency_key = ? AND revision = ? AND last_mutation_token = ?`
        )
        .bind(hexId(), principal.principal_id, task.state, canonicalJson({ result_sha256: resultSha }), ts, taskId, result_idempotency_key, task.revision + 1, mutationToken),
    ];
    for (const art of artifacts) {
      stmts.push(
        this.db
          .prepare(
            `INSERT OR IGNORE INTO agent_task_artifacts (artifact_id, task_id, direction, path, sha256, size_bytes, media_type, created_at)
             SELECT ?, task_id, 'output', ?, ?, ?, ?, ?
             FROM agent_tasks WHERE task_id = ? AND state = 'completed' AND result_idempotency_key = ? AND revision = ? AND last_mutation_token = ?`
          )
          .bind(hexId(), art.path, art.sha256, art.size_bytes ?? 0, art.media_type ?? null, ts, taskId, result_idempotency_key, task.revision + 1, mutationToken)
      );
    }
    const res = await this.db.batch(stmts);
    if ((res[0]?.meta?.changes ?? res[0]?.changes) !== 1) {
      throw new EdgeBrokerError('STALE_REVISION', 'Concurrent state change during submitResult.', 409);
    }
    return { task: await this._getTask(taskId), deduplicated: false };
  }

  async failTask(auth, taskId, { lease_token, code = 'EXECUTION_FAILED', message = 'Task failed', details = null, expected_revision }) {
    const principal = canonicalizePrincipal(auth);
    const task = await this._getTask(taskId);
    if (TERMINAL_STATES.has(task.state)) {
      throw new EdgeBrokerError('TERMINAL_IMMUTABLE', `Task is ${task.state}.`, 409);
    }
    this._checkExpectedRevision(task, expected_revision);

    const ts = this.now();
    this._requireLease(principal, task, lease_token, ts);

    const mutationToken = hexId();
    const errorEnvelope = { code, message, details, failed_by: principal.principal_id, failed_at: ts };
    const res = await this.db.batch([
      this.db
        .prepare(
          `UPDATE agent_tasks
           SET state = 'failed', lease_token = NULL, lease_owner_agent = NULL, lease_owner_principal = NULL,
               error_envelope_json = ?, revision = revision + 1, last_mutation_token = ?, updated_at = ?
           WHERE task_id = ? AND state IN ('claimed', 'running', 'awaiting_result')
             AND lease_token = ? AND lease_owner_principal = ? AND lease_owner_agent = ?
             AND lease_expires_at > ? AND revision = ?`
        )
        .bind(
          canonicalJson(errorEnvelope),
          mutationToken,
          ts,
          taskId,
          lease_token,
          principal.principal_id,
          principal.agent_id,
          ts,
          task.revision
        ),
      this.db
        .prepare(
          `INSERT INTO agent_task_events (event_id, task_id, event_type, actor_principal, from_state, to_state, detail_json, created_at)
           SELECT ?, task_id, 'task.failed', ?, ?, 'failed', ?, ?
           FROM agent_tasks WHERE task_id = ? AND state = 'failed' AND revision = ? AND last_mutation_token = ?`
        )
        .bind(hexId(), principal.principal_id, task.state, canonicalJson({ code, message }), ts, taskId, task.revision + 1, mutationToken),
    ]);
    if ((res[0]?.meta?.changes ?? res[0]?.changes) !== 1) {
      throw new EdgeBrokerError('STALE_REVISION', 'Concurrent state change during failTask.', 409);
    }
    return this._getTask(taskId);
  }

  async cancelTask(auth, taskId, reason = 'Cancelled', { expected_revision } = {}) {
    const principal = canonicalizePrincipal(auth);
    const task = await this._getTask(taskId);
    this._requireParticipant(principal, task);
    this._checkExpectedRevision(task, expected_revision);

    if (TERMINAL_STATES.has(task.state)) {
      throw new EdgeBrokerError('TERMINAL_IMMUTABLE', `Cannot cancel terminal task in state ${task.state}.`, 409);
    }
    const ts = this.now();
    const mutationToken = hexId();
    const res = await this.db.batch([
      this.db
        .prepare(
          `UPDATE agent_tasks
           SET state = 'cancelled', lease_token = NULL, lease_owner_agent = NULL, lease_owner_principal = NULL,
               cleanup_state = 'pending', revision = revision + 1, last_mutation_token = ?, updated_at = ?
           WHERE task_id = ? AND state NOT IN ('completed', 'failed', 'cancelled') AND revision = ?`
        )
        .bind(mutationToken, ts, taskId, task.revision),
      this.db
        .prepare(
          `UPDATE agent_wake_events SET status = 'cancelled', updated_at = ?
           WHERE task_id = ? AND status = 'pending'
             AND EXISTS (SELECT 1 FROM agent_tasks WHERE task_id = ? AND state = 'cancelled' AND revision = ? AND last_mutation_token = ?)`
        )
        .bind(ts, taskId, taskId, task.revision + 1, mutationToken),
      this.db
        .prepare(
          `INSERT INTO agent_task_cleanups (cleanup_id, task_id, target_agent, status, created_at, updated_at)
           SELECT ?, task_id, target_agent, 'pending', ?, ?
           FROM agent_tasks WHERE task_id = ? AND state = 'cancelled' AND revision = ? AND last_mutation_token = ?`
        )
        .bind(hexId(), ts, ts, taskId, task.revision + 1, mutationToken),
      this.db
        .prepare(
          `INSERT INTO agent_task_events (event_id, task_id, event_type, actor_principal, from_state, to_state, detail_json, created_at)
           SELECT ?, task_id, 'task.cancelled', ?, ?, 'cancelled', ?, ?
           FROM agent_tasks WHERE task_id = ? AND state = 'cancelled' AND revision = ? AND last_mutation_token = ?`
        )
        .bind(hexId(), principal.principal_id, task.state, canonicalJson({ reason }), ts, taskId, task.revision + 1, mutationToken),
    ]);
    if ((res[0]?.meta?.changes ?? res[0]?.changes) !== 1) {
      throw new EdgeBrokerError('STALE_REVISION', 'Concurrent state change during cancelTask.', 409);
    }
    return this._getTask(taskId);
  }

  async recordCleanupReceipt(auth, taskId, { cleanup_id, status, details = null, expected_revision }) {
    const principal = canonicalizePrincipal(auth);
    const task = await this._getTask(taskId);
    this._requireParticipant(principal, task);
    this._checkExpectedRevision(task, expected_revision);

    if (!['completed', 'failed'].includes(status)) {
      throw new EdgeBrokerError('INVALID_CLEANUP_STATUS', 'Cleanup status must be completed or failed.', 400);
    }
    const ts = this.now();
    const receipt = {
      cleanup_id,
      target_agent: task.target_agent,
      status,
      recorded_at: ts,
      recorded_by: principal.principal_id,
      details,
    };
    const existingReceipts = JSON.parse(task.cleanup_receipts_json || '[]');
    existingReceipts.push(receipt);

    const mutationToken = hexId();
    const res = await this.db.batch([
      this.db
        .prepare(
          `UPDATE agent_tasks SET cleanup_state = ?, cleanup_receipts_json = ?, revision = revision + 1, last_mutation_token = ?, updated_at = ?
           WHERE task_id = ? AND revision = ?`
        )
        .bind(status, canonicalJson(existingReceipts), mutationToken, ts, taskId, task.revision),
      this.db
        .prepare(
          `UPDATE agent_task_cleanups SET status = ?, receipt_json = ?, updated_at = ?
           WHERE cleanup_id = ? AND task_id = ?
             AND EXISTS (SELECT 1 FROM agent_tasks WHERE task_id = ? AND revision = ? AND last_mutation_token = ?)`
        )
        .bind(status, canonicalJson(receipt), ts, cleanup_id, taskId, taskId, task.revision + 1, mutationToken),
    ]);
    if ((res[0]?.meta?.changes ?? res[0]?.changes) !== 1) {
      throw new EdgeBrokerError('STALE_REVISION', 'Concurrent state change during recordCleanupReceipt.', 409);
    }
    if ((res[1]?.meta?.changes ?? res[1]?.changes) !== 1) {
      throw new EdgeBrokerError('NOT_FOUND', `Cleanup ${cleanup_id} not found for task ${taskId}.`, 404);
    }
    return this._getTask(taskId);
  }

  async _getTask(taskId) {
    const row = await this.db.prepare('SELECT * FROM agent_tasks WHERE task_id = ?').bind(taskId).first();
    if (!row) throw new EdgeBrokerError('NOT_FOUND', `Task ${taskId} not found.`, 404);
    return row;
  }
}
