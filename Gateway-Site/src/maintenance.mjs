export const OAUTH_PURGE_CURSOR_KEY = "gateway:maintenance:oauth-purge-cursor";

export function createScheduledMaintenance(provider) {
  if (!provider || typeof provider.purgeExpiredData !== "function") {
    throw new TypeError("provider.purgeExpiredData is required");
  }

  return async function scheduled(_event, env) {
    const kv = env?.OAUTH_KV;
    if (!kv || typeof kv.get !== "function" || typeof kv.put !== "function" || typeof kv.delete !== "function") {
      throw new TypeError("OAUTH_KV get/put/delete binding is required for resumable cleanup");
    }

    const cursor = await kv.get(OAUTH_PURGE_CURSOR_KEY);
    const options = { batchSize: 100 };
    if (cursor) options.cursor = cursor;

    const result = await provider.purgeExpiredData(env, options);
    if (typeof result?.cursor === "string" && result.cursor) {
      await kv.put(OAUTH_PURGE_CURSOR_KEY, result.cursor);
    } else if (result?.done === true) {
      await kv.delete(OAUTH_PURGE_CURSOR_KEY);
    } else {
      throw new Error("OAuth cleanup returned neither a continuation cursor nor done=true");
    }
    return result;
  };
}