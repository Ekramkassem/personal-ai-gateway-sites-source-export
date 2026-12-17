import test from "node:test";
import assert from "node:assert/strict";
import { createScheduledMaintenance, OAUTH_PURGE_CURSOR_KEY } from "../src/maintenance.mjs";

test("scheduled OAuth cleanup resumes its cursor and clears it after completion", async () => {
  let storedCursor = null;
  const calls = [];
  const kv = {
    async get(key) {
      assert.equal(key, OAUTH_PURGE_CURSOR_KEY);
      return storedCursor;
    },
    async put(key, value) {
      assert.equal(key, OAUTH_PURGE_CURSOR_KEY);
      storedCursor = value;
    },
    async delete(key) {
      assert.equal(key, OAUTH_PURGE_CURSOR_KEY);
      storedCursor = null;
    },
  };
  const provider = {
    async purgeExpiredData(env, options) {
      assert.equal(env.OAUTH_KV, kv);
      calls.push({ ...options });
      return calls.length === 1
        ? { grantsChecked: 100, grantsPurged: 0, tokensChecked: 0, tokensPurged: 0, done: false, cursor: "resume-token-sample" }
        : { grantsChecked: 25, grantsPurged: 1, tokensChecked: 15, tokensPurged: 0, done: true };
    },
  };

  const scheduled = createScheduledMaintenance(provider);
  await scheduled({}, { OAUTH_KV: kv });
  assert.equal(storedCursor, "resume-token-sample");
  await scheduled({}, { OAUTH_KV: kv });

  assert.deepEqual(calls, [
    { batchSize: 100 },
    { batchSize: 100, cursor: "resume-token-sample" },
  ]);
  assert.equal(storedCursor, null);
});

test("scheduled OAuth cleanup fails closed if the provider omits its cursor and done flag", async () => {
  const kv = {
    async get() { return null; },
    async put() {},
    async delete() {},
  };
  const scheduled = createScheduledMaintenance({
    async purgeExpiredData() { return { done: false }; },
  });
  await assert.rejects(
    scheduled({}, { OAUTH_KV: kv }),
    /neither a continuation cursor nor done=true/,
  );
});