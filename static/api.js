const operations = new Set([
  "playback",
  "cast",
  "progress",
  "network",
  "response",
  "render",
]);
const codes = new Set([
  "aborted",
  "network",
  "decode",
  "unsupported",
  "timeout",
  "unavailable",
  "invalid",
  "unknown",
  "other",
]);
const serverReasons = new Set([
  "invalid_request",
  "unauthorized",
  "forbidden",
  "not_found",
  "method_not_allowed",
  "conflict",
  "viewer_changed",
  "payload_too_large",
  "unsupported_media_type",
  "range_not_satisfiable",
  "rate_limited",
  "internal_error",
  "upstream_error",
  "service_unavailable",
  "http_error",
  "extractor_busy",
  "extractor_failed",
  "invalid_channel_source",
  "storage_delete_failed",
]);
const methods = new Set(["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]);
const jsonHeaders = { "Content-Type": "application/json" };
const handled = new WeakSet();
const reportedAt = new Map();

function requestOperation(path) {
  switch (path) {
    case "/api/session":
      return "session";
    case "/api/setup":
      return "setup";
    case "/api/login":
      return "login";
    case "/api/logout":
      return "logout";
    case "/api/library":
      return "library";
    case "/api/discover":
      return "discover";
    case "/api/discover/search":
      return "discover-search";
    case "/api/discover/download":
      return "discover-download";
    case "/api/users":
      return "users";
    case "/api/channels":
      return "channels";
    case "/api/storage":
      return "storage";
    case "/api/storage/delete":
      return "storage-delete";
    case "/api/storage/retry":
      return "storage-retry";
    case "/api/settings":
      return "settings";
    case "/api/queue":
      return "queue";
  }
  if (/^\/api\/users\/\d+$/.test(path)) return "user-update";
  if (/^\/api\/channels\/\d+$/.test(path)) return "channel-access";
  if (/^\/api\/channels\/\d+\/sync$/.test(path)) return "channel-sync";
  if (/^\/api\/channels\/\d+\/playback-rate$/.test(path))
    return "channel-playback-rate";
  if (/^\/api\/videos\/[^/?#]+\/cast$/.test(path)) return "cast";
  if (/^\/api\/videos\/[^/?#]+\/progress$/.test(path)) return "progress";
  return "api";
}

function requestDetails(path, method) {
  return {
    request: requestOperation(path),
    method: methods.has(method) ? method : "OTHER",
  };
}

function responseDetails(response) {
  const requestId = response.headers.get("X-Request-ID");
  return {
    status: response.status,
    ...(requestId?.length === 32 && /^[a-f0-9]+$/.test(requestId)
      ? { requestId }
      : {}),
  };
}

function reportClientError(operation, code, error, details) {
  if (code === "aborted" || error?.name === "AbortError") return;
  if (error && typeof error === "object") {
    if (handled.has(error)) return;
    handled.add(error);
  }
  console.error("[Algonope] Browser failure", { operation, code, ...details });

  // Sample repeated failures without losing local diagnostics. Never use
  // the API helper here: a failed report must not generate another report.
  const key = `${operation}:${code}`;
  const now = performance.now();
  if (now - (reportedAt.get(key) ?? -Infinity) < 30_000) return;
  reportedAt.set(key, now);
  void fetch("/api/client-errors", {
    method: "POST",
    credentials: "same-origin",
    mode: "same-origin",
    redirect: "error",
    referrerPolicy: "no-referrer",
    keepalive: true,
    headers: jsonHeaders,
    body: JSON.stringify({ operation, code }),
  }).catch(() => {});
}

export function reportError(operation, code, error) {
  if (!operations.has(operation)) return;
  reportClientError(operation, codes.has(code) ? code : "other", error);
}

export function mediaErrorCode(error) {
  switch (error?.code) {
    case 1:
      return "aborted";
    case 2:
      return "network";
    case 3:
      return "decode";
    case 4:
      return "unsupported";
    default:
      return "unknown";
  }
}

async function request(path, method, body, viewerId, keepalive = false) {
  method = method.toUpperCase();
  const options = { method };
  if (method !== "GET" && method !== "HEAD") {
    options.headers = jsonHeaders;
    options.body = JSON.stringify(body);
  }
  if (viewerId != null) {
    options.headers = {
      ...options.headers,
      "X-Algonope-Viewer": String(viewerId),
    };
  }
  if (keepalive) options.keepalive = true;

  let response;
  try {
    response = await fetch(path, options);
  } catch (cause) {
    if (cause?.name === "AbortError") throw cause;
    const error = new Error("Could not reach the server.");
    reportClientError(
      keepalive ? "progress" : "network",
      cause?.name === "TimeoutError" ? "timeout" : "network",
      error,
      requestDetails(path, method),
    );
    throw error;
  }
  const reason = response.ok ? null : response.headers.get("X-Error-Code");
  if (!response.ok) {
    const { request: operation, method: safeMethod } = requestDetails(
      path,
      method,
    );
    console.error("[Algonope] HTTP request failed", {
      operation,
      method: safeMethod,
      ...responseDetails(response),
      reason: serverReasons.has(reason) ? reason : "http_error",
    });
  }
  if (
    (response.status === 409 && reason === "viewer_changed") ||
    (!keepalive &&
      response.status === 401 &&
      path !== "/api/login" &&
      path !== "/api/session")
  ) {
    window.dispatchEvent(new Event("session-unauthorized"));
  }
  // Progress saves only use the HTTP status, including on page exit.
  if (keepalive && response.ok) return;
  let result = null;
  let parseCode = "invalid";
  if (!keepalive) {
    try {
      result = await response.json();
    } catch (error) {
      if (response.ok) {
        if (error?.name === "AbortError") throw error;
        if (error?.name === "TypeError") parseCode = "network";
      }
    }
  }
  if (
    !response.ok ||
    !result ||
    typeof result !== "object" ||
    Array.isArray(result)
  ) {
    const message = result?.error;
    const error = new Error(
      response.ok
        ? "Could not read the server response."
        : typeof message === "string" && message
          ? message
          : `Request failed (${response.status}).`,
    );
    error.status = response.status;
    if (response.ok) {
      reportClientError("response", parseCode, error, {
        ...requestDetails(path, method),
        ...responseDetails(response),
      });
    } else {
      handled.add(error);
    }
    throw error;
  }
  return result;
}

export async function api(path, method = "GET", body = {}, viewerId) {
  return request(path, method, body, viewerId);
}

export function saveProgress(path, body, viewerId) {
  return request(path, "POST", body, viewerId, true);
}

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === false || value == null) continue;
    if (name.startsWith("on") && typeof value === "function") {
      node.addEventListener(name.slice(2).toLowerCase(), value);
    } else {
      node.setAttribute(name, value === true ? "" : value);
    }
  }
  for (const child of children) {
    if (child != null)
      node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

let announcementFrame;
export function notify(message) {
  const region = document.getElementById("shell-announcement");
  cancelAnimationFrame(announcementFrame);
  region.textContent = "";
  announcementFrame = requestAnimationFrame(() => {
    region.textContent = message;
  });
}
