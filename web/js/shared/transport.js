const AUTH_REFRESH_INTERVAL_MS = 15 * 60 * 1000;
const AUTH_REFRESH_RETRY_MS = 30 * 1000;
const AUTH_REFRESH_TIMEOUT_MS = 10 * 1000;
let authRefreshEnabled = false;
let authRefreshDue = 0;
let authRefreshPending = null;
let authRefreshErrorReported = false;
let authReauthTriggered = false;
let reportAuthRefreshError = null;

function enableAuthRefresh(onError) {
  reportAuthRefreshError = onError;
  authRefreshEnabled = true;
}

async function refreshAuthIfNeeded() {
  if (!authRefreshEnabled) return;
  if (authRefreshPending) return authRefreshPending;
  if (Date.now() < authRefreshDue) return;
  authRefreshPending = (async () => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), AUTH_REFRESH_TIMEOUT_MS);
    try {
      const response = await fetch("/.auth/refresh", {
        method: "GET", credentials: "same-origin", cache: "no-store", redirect: "error",
        signal: controller.signal,
      });
      if (!response.ok || response.redirected) {
        throw new Error(`HTTP ${response.status}`);
      }
      authRefreshErrorReported = false;
      authReauthTriggered = false;
      authRefreshDue = Date.now() + AUTH_REFRESH_INTERVAL_MS;
    } catch (error) {
      authRefreshDue = Date.now() + AUTH_REFRESH_RETRY_MS;
      if (!authRefreshErrorReported) {
        authRefreshErrorReported = true;
        const message = `Could not renew your session. Requests may fail; sign in again if needed. (${error.message})`;
        if (reportAuthRefreshError) reportAuthRefreshError(message);
        else console.error(message);
      }
    } finally {
      clearTimeout(timeout);
      authRefreshPending = null;
    }
  })();
  return authRefreshPending;
}

async function sendRequest(url, options) {
  options?.signal?.throwIfAborted();
  await refreshAuthIfNeeded();
  options?.signal?.throwIfAborted();
  const response = await fetch(url, options);
  if (
    response.status === 401
    && authRefreshEnabled
    && authRefreshErrorReported
    && !authReauthTriggered
    && typeof url === "string"
    && url.startsWith("/api/")
    && typeof window !== "undefined"
  ) {
    authReauthTriggered = true;
    const location = window.location || {};
    const path = `${location.pathname || "/"}${location.search || ""}${location.hash || ""}`;
    const loginUrl = `/.auth/login/aad?post_login_redirect_uri=${encodeURIComponent(path || "/")}`;
    if (typeof location.assign === "function") location.assign(loginUrl);
    else location.href = loginUrl;
  }
  return response;
}
