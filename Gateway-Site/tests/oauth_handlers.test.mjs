import test from "node:test";
import assert from "node:assert/strict";
import { OWNER_SCOPE, REFRESH_SCOPE, createGatewayApiHandler, createDefaultHandler } from "../src/handlers.mjs";

const ORIGIN = "https://personal-ai-gateway.sharmayoussef.workers.dev";
const ENV = {
  MCP_RESOURCE: ORIGIN + "/",
  OWNER_GITHUB_LOGIN: "Ekramkassem",
  GITHUB_CLIENT_ID: "test-client-id",
  GITHUB_CLIENT_SECRET: "test-client-secret",
};

function makeAuthRequest() {
  return {
    clientId: "chatgpt-test-client",
    redirectUri: "https://chatgpt.com/oauth/callback",
    scope: [OWNER_SCOPE, REFRESH_SCOPE],
    state: "chatgpt-state",
    issuer: ORIGIN,
  };
}

test("both MCP paths require owner identity and owner scope", async () => {
  const forwarded = [];
  const api = createGatewayApiHandler({
    async fetch(request) {
      const path = new URL(request.url).pathname;
      forwarded.push(path);
      return Response.json({ path });
    },
  });
  for (const path of ["/mcp", "/clone/mcp"]) {
    const response = await api.fetch(new Request(ORIGIN + path, { method: "POST" }), ENV, {
      props: { login: "Ekramkassem" },
      auth: { scope: [OWNER_SCOPE] },
    });
    assert.equal(response.status, 200);
    assert.equal((await response.json()).path, path);
  }
  const wrongUser = await api.fetch(new Request(ORIGIN + "/mcp"), ENV, {
    props: { login: "someone-else" }, auth: { scope: [OWNER_SCOPE] },
  });
  assert.equal(wrongUser.status, 403);
  const missingScope = await api.fetch(new Request(ORIGIN + "/clone/mcp"), ENV, {
    props: { login: "Ekramkassem" }, auth: { scope: ["mcp:read"] },
  });
  assert.equal(missingScope.status, 403);
  assert.deepEqual(forwarded, ["/mcp", "/clone/mcp"]);
});

test("validated OAuth errors redirect safely, while untrusted errors stay local", async () => {
  const redirectTo = "https://chatgpt.com/oauth/callback?error=invalid_request&state=trusted-state";
  const redirectingOauth = {
    async parseAuthRequest() {
      const error = new Error("invalid request");
      error.name = "AuthorizationError";
      error.redirectTo = redirectTo;
      throw error;
    },
  };
  const redirected = await createDefaultHandler().fetch(
    new Request(ORIGIN + "/authorize"),
    { ...ENV, OAUTH_PROVIDER: redirectingOauth },
  );
  assert.equal(redirected.status, 302);
  assert.equal(redirected.headers.get("Location"), redirectTo);
  assert.equal(redirected.headers.get("Cache-Control"), "no-store");

  const localOauth = {
    async parseAuthRequest() {
      const error = new Error("untrusted redirect");
      error.name = "AuthorizationError";
      error.description = "The OAuth request is invalid.";
      throw error;
    },
  };
  const local = await createDefaultHandler().fetch(
    new Request(ORIGIN + "/authorize"),
    { ...ENV, OAUTH_PROVIDER: localOauth },
  );
  assert.equal(local.status, 400);
  assert.equal(local.headers.get("Location"), null);
});
test("consent page is no-store, unframeable, and HTML escaped", async () => {
  const oauth = {
    async parseAuthRequest() { return makeAuthRequest(); },
    async describeConsent() {
      return {
        clientName: '<img src=x onerror="alert(1)">',
        clientDomain: "chatgpt.com",
        redirectHost: "chatgpt.com",
        redirectIsLoopback: false,
        scope: [OWNER_SCOPE, REFRESH_SCOPE],
      };
    },
    async beginConsent() {
      return { handle: "one-time-handle", headers: new Headers({ "Set-Cookie": "consent-bound=1; Secure; HttpOnly" }) };
    },
  };
  const response = await createDefaultHandler().fetch(
    new Request(ORIGIN + "/authorize"),
    { ...ENV, OAUTH_PROVIDER: oauth },
  );
  const html = await response.text();
  assert.equal(response.status, 200);
  assert.match(html, /&#60;img/);
  assert.doesNotMatch(html, /<img src=x/);
  assert.match(html, /one-time-handle/);
  assert.match(html, /name='scope' value='gateway:owner'/);
  assert.match(html, /name='scope' value='offline_access'/);
  assert.match(html, /refresh tokens/);
  assert.equal(response.headers.get("X-Frame-Options"), "DENY");
  assert.match(response.headers.get("Content-Security-Policy"), /frame-ancestors 'none'/);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
});

test("consent approval starts GitHub PKCE and keeps verifier server-side", async () => {
  let approvedScope;
  let upstreamData;
  let upstreamHeaders;
  const oauth = {
    async approveConsent(_request, handle, options) {
      assert.equal(handle, "one-time-handle");
      approvedScope = options.scope;
      return { request: makeAuthRequest(), headers: new Headers({ "Set-Cookie": "approved=1" }) };
    },
    async beginUpstream(_request, options) {
      upstreamData = options.data;
      upstreamHeaders = options.headers;
      return { state: "provider-state", headers: new Headers(upstreamHeaders) };
    },
  };
  const form = new URLSearchParams({ handle: "one-time-handle", decision: "approve" });
  form.append("scope", OWNER_SCOPE);
  form.append("scope", REFRESH_SCOPE);
  const response = await createDefaultHandler().fetch(
    new Request(ORIGIN + "/authorize", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: form,
    }),
    { ...ENV, OAUTH_PROVIDER: oauth },
  );
  const location = new URL(response.headers.get("Location"));
  assert.equal(response.status, 302);
  assert.equal(location.origin, "https://github.com");
  assert.equal(location.pathname, "/login/oauth/authorize");
  assert.equal(location.searchParams.get("state"), "provider-state");
  assert.equal(location.searchParams.get("code_challenge_method"), "S256");
  assert.equal(location.searchParams.get("allow_signup"), "false");
  assert.equal(location.searchParams.get("scope"), "read:user");
  assert.deepEqual(approvedScope, [OWNER_SCOPE, REFRESH_SCOPE]);
  assert.equal(typeof upstreamData.verifier, "string");
  assert.equal(location.searchParams.get("code_challenge").length, 43);
  assert.ok(upstreamHeaders instanceof Headers);
  assert.equal(location.searchParams.has("code_verifier"), false);
});

test("GitHub callback grants only the configured owner and uses upstream PKCE", async () => {
  let completed;
  let tokenBody;
  const oauth = {
    async finishUpstream() {
      return {
        request: makeAuthRequest(),
        data: { verifier: "test-code-verifier" },
        headers: new Headers({ "Set-Cookie": "upstream=cleared; Max-Age=0" }),
      };
    },
    async completeAuthorization(options) {
      completed = options;
      return { redirectTo: "https://chatgpt.com/oauth/callback?code=issued" };
    },
  };
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options) => {
    if (String(url) === "https://github.com/login/oauth/access_token") {
      tokenBody = new URLSearchParams(options.body);
      return Response.json({ access_token: "test-only-token" });
    }
    if (String(url) === "https://api.github.com/user") {
      assert.equal(options.headers.Authorization, "Bearer test-only-token");
      return Response.json({ login: "Ekramkassem", name: "Gateway Owner" });
    }
    throw new Error("Unexpected test fetch URL");
  };
  try {
    const response = await createDefaultHandler().fetch(
      new Request(ORIGIN + "/callback?code=github-code&state=provider-state"),
      { ...ENV, OAUTH_PROVIDER: oauth },
    );
    assert.equal(response.status, 302);
    assert.equal(response.headers.get("Location"), "https://chatgpt.com/oauth/callback?code=issued");
    assert.match(response.headers.get("Set-Cookie"), /upstream=cleared/);
    assert.equal(tokenBody.get("code_verifier"), "test-code-verifier");
    assert.equal(completed.userId, "ekramkassem");
    assert.deepEqual(completed.scope, [OWNER_SCOPE, REFRESH_SCOPE]);
    assert.equal(completed.props.login, "ekramkassem");
    assert.equal(Object.hasOwn(completed.props, "accessToken"), false);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("non-owner GitHub accounts are denied without minting Gateway tokens", async () => {
  let completed = false;
  const oauth = {
    async finishUpstream() {
      return { request: makeAuthRequest(), data: { verifier: "test-verifier" }, headers: new Headers() };
    },
    async completeAuthorization() {
      completed = true;
      return { redirectTo: "https://chatgpt.com/unused" };
    },
  };
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    if (String(url) === "https://github.com/login/oauth/access_token") {
      return Response.json({ access_token: "test-only-token" });
    }
    if (String(url) === "https://api.github.com/user") {
      return Response.json({ login: "not-the-owner" });
    }
    throw new Error("Unexpected test fetch URL");
  };
  try {
    const response = await createDefaultHandler().fetch(
      new Request(ORIGIN + "/callback?code=github-code"),
      { ...ENV, OAUTH_PROVIDER: oauth },
    );
    const location = new URL(response.headers.get("Location"));
    assert.equal(response.status, 302);
    assert.equal(location.searchParams.get("error"), "access_denied");
    assert.equal(location.searchParams.get("state"), "chatgpt-state");
    assert.equal(location.searchParams.get("iss"), ORIGIN);
    assert.equal(completed, false);
  } finally {
    globalThis.fetch = originalFetch;
  }
});