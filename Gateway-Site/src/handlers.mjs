export const OWNER_SCOPE = "gateway:owner";
export const REFRESH_SCOPE = "offline_access";

const NO_STORE = {
  "Cache-Control": "no-store",
  "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
};

function textResponse(message, status = 400) {
  return new Response(message, {
    status,
    headers: { ...NO_STORE, "Content-Type": "text/plain; charset=utf-8" },
  });
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => "&#" + ch.charCodeAt(0) + ";");
}

function assertExpectedOrigin(request, env) {
  if (typeof env.MCP_RESOURCE !== "string" || !env.MCP_RESOURCE) {
    throw new Error("MCP_RESOURCE is not configured");
  }
  if (new URL(request.url).origin !== new URL(env.MCP_RESOURCE).origin) {
    throw new Error("Unexpected OAuth request origin");
  }
}

function oauthErrorRedirect(authRequest, headers, code, description) {
  const target = new URL(authRequest.redirectUri);
  target.searchParams.set("error", code);
  target.searchParams.set("error_description", String(description).slice(0, 240));
  if (authRequest.state) target.searchParams.set("state", authRequest.state);
  if (authRequest.issuer) target.searchParams.set("iss", authRequest.issuer);
  const responseHeaders = new Headers(headers);
  responseHeaders.set("Location", target.toString());
  responseHeaders.set("Cache-Control", "no-store");
  return new Response(null, { status: 302, headers: responseHeaders });
}

function renderConsentPage(details, handle) {
  const clientName = escapeHtml(details.clientName || "Unknown MCP client");
  const redirectHost = escapeHtml(details.redirectHost || "unknown");
  const domain = details.clientDomain
    ? "<p>Verified client domain: <strong>" + escapeHtml(details.clientDomain) + "</strong></p>"
    : "<p>This client name is self-asserted and its publisher domain is not verified.</p>";
  const scopes = (Array.isArray(details.scope) ? details.scope : [OWNER_SCOPE])
    .filter((scope) => typeof scope === "string" && scope.length > 0)
    .map((scope) => {
      const safeScope = escapeHtml(scope);
      const description = scope === REFRESH_SCOPE
        ? "Keep the connection active by allowing refresh tokens."
        : "Gateway owner access.";
      return "<label><input type='checkbox' name='scope' value='" + safeScope + "' checked> <code>" + safeScope + "</code> — " + description + "</label>";
    })
    .join("<br>");
  const loopback = details.redirectIsLoopback
    ? "<p><strong>Warning:</strong> this client redirects to an application on this computer.</p>"
    : "";
  return [
    "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
    "<meta name='viewport' content='width=device-width,initial-scale=1'>",
    "<meta name='referrer' content='no-referrer'><title>Authorize Personal AI Gateway</title>",
    "<style>:root{color-scheme:light dark;font-family:system-ui,sans-serif}",
    "body{max-width:620px;margin:8vh auto;padding:24px;line-height:1.55}",
    "main{border:1px solid #8886;border-radius:14px;padding:24px}",
    ".actions{display:flex;gap:12px;flex-wrap:wrap;margin-top:24px}",
    "button{padding:12px 20px;border-radius:8px;border:1px solid #888;cursor:pointer}",
    ".approve{font-weight:700}</style></head><body><main>",
    "<h1>Authorize Personal AI Gateway</h1><p><strong>", clientName,
    "</strong> is requesting access.</p>", domain,
    "<p>OAuth will return the authorization response to <strong>", redirectHost, "</strong>.</p>",
    loopback,
    "<p>This grants the owner-only Gateway MCP permission. The authenticated GitHub account must also match the configured owner account.</p>",
    "<h2>Permissions requested</h2><form method='post' action='/authorize'>",
    "<div>", scopes || "<label><input type='checkbox' name='scope' value='" + OWNER_SCOPE + "' checked> <code>" + OWNER_SCOPE + "</code></label>",
    "</div>",
    "<input type='hidden' name='handle' value='", escapeHtml(handle), "'>",
    "<div class='actions'><button type='submit' name='decision' value='deny'>Deny</button>",
    "<button class='approve' type='submit' name='decision' value='approve'>Continue with GitHub</button></div>",
    "</form></main></body></html>",
  ].join("");
}

function isOAuthInputError(error) {
  return error?.name === "AuthorizationError" || error?.name === "CimdFetchError";
}

function localOAuthError(error) {
  if (typeof error?.redirectTo === "string") {
    return new Response(null, {
      status: 302,
      headers: { ...NO_STORE, Location: error.redirectTo },
    });
  }
  const message = error?.name === "CimdFetchError"
    ? "The OAuth client metadata could not be verified. Start the connection again."
    : String(error?.description || "The OAuth request is invalid.");
  return textResponse(message, 400);
}

function base64Url(bytes) {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

function newVerifier() {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  return base64Url(bytes);
}

async function s256(verifier) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return base64Url(new Uint8Array(digest));
}

async function exchangeGitHubCode(code, verifier, redirectUri, env) {
  const body = new URLSearchParams({
    client_id: env.GITHUB_CLIENT_ID,
    client_secret: env.GITHUB_CLIENT_SECRET,
    code,
    redirect_uri: redirectUri,
    code_verifier: verifier,
  });
  const response = await fetch("https://github.com/login/oauth/access_token", {
    method: "POST",
    redirect: "error",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/x-www-form-urlencoded",
      "User-Agent": "Personal-AI-Gateway",
    },
    body,
  });
  if (!response.ok) throw new Error("GitHub token exchange failed");
  const payload = await response.json();
  if (typeof payload.access_token !== "string" || !payload.access_token) {
    throw new Error("GitHub did not return an access token");
  }
  return payload.access_token;
}

async function getGitHubUser(accessToken) {
  const response = await fetch("https://api.github.com/user", {
    method: "GET",
    redirect: "error",
    headers: {
      Authorization: "Bearer " + accessToken,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "Personal-AI-Gateway",
    },
  });
  if (!response.ok) throw new Error("GitHub account lookup failed");
  const user = await response.json();
  if (typeof user.login !== "string" || !user.login) {
    throw new Error("GitHub returned an invalid account profile");
  }
  return user;
}

async function authorizeGet(request, env) {
  const oauth = env.OAUTH_PROVIDER;
  try {
    const authRequest = await oauth.parseAuthRequest(request);
    const details = await oauth.describeConsent(authRequest);
    const consent = await oauth.beginConsent(authRequest);
    const headers = new Headers(consent.headers);
    headers.set("Content-Type", "text/html; charset=utf-8");
    headers.set("Cache-Control", "no-store");
    headers.set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'");
    headers.set("X-Frame-Options", "DENY");
    headers.set("Referrer-Policy", "no-referrer");
    return new Response(renderConsentPage(details, consent.handle), { status: 200, headers });
  } catch (error) {
    if (isOAuthInputError(error)) return localOAuthError(error);
    throw error;
  }
}

async function authorizePost(request, env) {
  const oauth = env.OAUTH_PROVIDER;
  let form;
  try {
    form = await request.formData();
  } catch {
    return textResponse("Invalid consent form.");
  }
  const handle = String(form.get("handle") ?? "");
  const decision = String(form.get("decision") ?? "");
  if (!handle || handle.length > 256) return textResponse("Missing or invalid consent handle.");
  try {
    if (decision === "deny") {
      const denied = await oauth.denyConsent(request, handle);
      const deniedHeaders = new Headers(denied.headers);
      deniedHeaders.set("Cache-Control", "no-store");
      return new Response(null, { status: 302, headers: deniedHeaders });
    }
    if (decision !== "approve") return textResponse("Invalid consent decision.");
    if (!env.GITHUB_CLIENT_ID || !env.OWNER_GITHUB_LOGIN) {
      return textResponse("GitHub owner authentication is not configured.", 503);
    }

    const selectedScopes = form.getAll("scope").map((value) => String(value)).filter(Boolean);
    if (!selectedScopes.includes(OWNER_SCOPE)) {
      return textResponse("Gateway owner access is required to continue.", 400);
    }
    const approved = await oauth.approveConsent(request, handle, { scope: selectedScopes });
    const verifier = newVerifier();
    const upstream = await oauth.beginUpstream(approved.request, {
      data: { verifier },
      headers: approved.headers,
    });

    const redirectUri = new URL("/callback", request.url).href;
    const githubUrl = new URL("https://github.com/login/oauth/authorize");
    githubUrl.searchParams.set("client_id", env.GITHUB_CLIENT_ID);
    githubUrl.searchParams.set("redirect_uri", redirectUri);
    githubUrl.searchParams.set("scope", "read:user");
    githubUrl.searchParams.set("state", upstream.state);
    githubUrl.searchParams.set("code_challenge", await s256(verifier));
    githubUrl.searchParams.set("code_challenge_method", "S256");
    githubUrl.searchParams.set("allow_signup", "false");

    const headers = new Headers(upstream.headers);
    headers.set("Location", githubUrl.toString());
    headers.set("Cache-Control", "no-store");
    return new Response(null, { status: 302, headers });
  } catch (error) {
    if (isOAuthInputError(error)) return localOAuthError(error);
    throw error;
  }
}

async function githubCallback(request, env) {
  const oauth = env.OAUTH_PROVIDER;
  let resumed;
  try {
    resumed = await oauth.finishUpstream(request);
  } catch (error) {
    if (isOAuthInputError(error)) return localOAuthError(error);
    throw error;
  }

  const authRequest = resumed.request;
  const data = resumed.data;
  const headers = resumed.headers;
  const url = new URL(request.url);
  if (url.searchParams.has("error")) {
    return oauthErrorRedirect(authRequest, headers, "access_denied", "GitHub sign-in was cancelled.");
  }
  const code = url.searchParams.get("code");
  if (!code || typeof data?.verifier !== "string" || !data.verifier) {
    return oauthErrorRedirect(authRequest, headers, "invalid_request", "The GitHub callback was incomplete.");
  }

  const ownerLogin = String(env.OWNER_GITHUB_LOGIN || "").trim().toLowerCase();
  if (!ownerLogin || !env.GITHUB_CLIENT_ID || !env.GITHUB_CLIENT_SECRET) {
    return textResponse("GitHub owner authentication is not configured.", 503);
  }

  try {
    const redirectUri = new URL("/callback", request.url).href;
    const accessToken = await exchangeGitHubCode(code, data.verifier, redirectUri, env);
    const profile = await getGitHubUser(accessToken);
    const login = profile.login.toLowerCase();
    if (login !== ownerLogin) {
      return oauthErrorRedirect(authRequest, headers, "access_denied", "This GitHub account is not authorized for this Gateway.");
    }

    const authorization = await oauth.completeAuthorization({
      request: authRequest,
      userId: login,
      metadata: { githubLogin: login },
      scope: Array.isArray(authRequest.scope) ? authRequest.scope : [OWNER_SCOPE],
      props: {
        login,
        displayName: typeof profile.name === "string" && profile.name ? profile.name : profile.login,
      },
    });
    const responseHeaders = new Headers(headers);
    responseHeaders.set("Location", authorization.redirectTo);
    responseHeaders.set("Cache-Control", "no-store");
    return new Response(null, { status: 302, headers: responseHeaders });
  } catch {
    return oauthErrorRedirect(authRequest, headers, "temporarily_unavailable", "GitHub authentication could not be completed. Try again.");
  }
}

export function createGatewayApiHandler(gatewayWorker) {
  if (!gatewayWorker || typeof gatewayWorker.fetch !== "function") {
    throw new TypeError("gatewayWorker.fetch is required");
  }
  return {
    async fetch(request, env, ctx) {
      const configuredOwner = String(env.OWNER_GITHUB_LOGIN || "").trim().toLowerCase();
      const authenticatedLogin = String(ctx?.props?.login || "").trim().toLowerCase();
      if (!configuredOwner || authenticatedLogin !== configuredOwner) {
        return textResponse("Forbidden: owner authentication required.", 403);
      }
      const rawScope = ctx?.auth?.scope;
      const scopes = Array.isArray(rawScope)
        ? rawScope
        : String(rawScope || "").split(/\s+/).filter(Boolean);
      if (!scopes.includes(OWNER_SCOPE)) {
        return new Response(JSON.stringify({ error: "insufficient_scope" }), {
          status: 403,
          headers: {
            ...NO_STORE,
            "Content-Type": "application/json",
            "WWW-Authenticate": 'Bearer error="insufficient_scope", scope="' + OWNER_SCOPE + '"',
          },
        });
      }
      return gatewayWorker.fetch(request, env, ctx);
    },
  };
}

export function createDefaultHandler() {
  return {
    async fetch(request, env) {
      const url = new URL(request.url);
      if (url.pathname === "/healthz" && request.method === "GET") {
        return Response.json({ status: "ok", service: "personal-ai-gateway" }, { headers: NO_STORE });
      }
      if (url.pathname === "/authorize" || url.pathname === "/callback") assertExpectedOrigin(request, env);
      if (url.pathname === "/authorize") {
        if (request.method === "GET") return authorizeGet(request, env);
        if (request.method === "POST") return authorizePost(request, env);
        return new Response(null, { status: 405, headers: { Allow: "GET, POST" } });
      }
      if (url.pathname === "/callback") {
        if (request.method === "GET") return githubCallback(request, env);
        return new Response(null, { status: 405, headers: { Allow: "GET" } });
      }
      return textResponse("Not found.", 404);
    },
  };
}