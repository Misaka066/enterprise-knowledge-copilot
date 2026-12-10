const API_BASE =
  process.env.NEXT_PUBLIC_API_BASE ?? "http://127.0.0.1:8000/api/v1";

export const AUTH_EXPIRED_EVENT = "ekc:auth-expired";
export const COOKIE_SESSION_TOKEN = "cookie-session";
export type CookieSessionProbeResult =
  | "authenticated"
  | "anonymous"
  | "unavailable";
const CSRF_COOKIE_NAME =
  process.env.NEXT_PUBLIC_CSRF_COOKIE_NAME ?? "ekc_csrf";
// Cookie presence is unknown until login or an explicit /me probe succeeds.
// Starting true caused unauthenticated pages to fire a storm of 401s.
let cookieSessionActive = false;
let cookieSessionGeneration = 0;

export class ApiError extends Error {
  status: number;
  code?: string;
  requestId?: string;

  constructor(message: string, status: number, code?: string, requestId?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
  }
}

export function getStoredToken(): string {
  return cookieSessionActive ? COOKIE_SESSION_TOKEN : "";
}

export function markCookieSessionActive(): void {
  cookieSessionActive = true;
  cookieSessionGeneration += 1;
}

export function setStoredToken(token: string): void {
  // Compatibility name for callers migrating from bearer auth. The actual
  // access token is HttpOnly and is never written to Web Storage.
  void token;
  markCookieSessionActive();
}

export function clearStoredToken(): void {
  cookieSessionActive = false;
  cookieSessionGeneration += 1;
}

function notifyAuthExpired(): void {
  if (typeof window === "undefined") return;
  clearStoredToken();
  window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT));
}

async function parseError(
  res: Response,
  fallback: string,
  authenticatedRequest: boolean,
  requestGeneration: number,
): Promise<ApiError> {
  let message = fallback;
  let code: string | undefined;
  const requestId = res.headers.get("X-Request-ID") || undefined;
  try {
    const data = await res.json();
    const detail = data.detail;
    if (typeof detail === "string") message = detail;
    else if (Array.isArray(detail)) {
      const messages = detail
        .map((item) => {
          if (!item || typeof item !== "object" || typeof item.msg !== "string") return "";
          const location = Array.isArray(item.loc)
            ? item.loc.filter((part: unknown) => typeof part === "string" || typeof part === "number").join(".")
            : "";
          return location ? `${location}: ${item.msg}` : item.msg;
        })
        .filter(Boolean);
      if (messages.length) message = messages.join("；");
    } else if (detail && typeof detail === "object") {
      if (typeof detail.message === "string") message = detail.message;
      if (typeof detail.code === "string") code = detail.code;
    }
    if (!code && typeof data.code === "string") code = data.code;
    if (message === fallback && typeof data.message === "string") message = data.message;
  } catch {
    // Keep the request-specific fallback when the response is not JSON.
  }
  // A request from a previous cookie session may finish after a login/account
  // switch. Its 401 must not clear the new session.
  if (
    res.status === 401
    && authenticatedRequest
    && cookieSessionActive
    && cookieSessionGeneration === requestGeneration
  ) notifyAuthExpired();
  return new ApiError(message, res.status, code, requestId);
}

type RequestOptions = {
  token?: string;
  signal?: AbortSignal;
  errorMessage?: string;
  lastEventId?: string;
  idempotencyKey?: string;
};

export function createIdempotencyKey(): string {
  return globalThis.crypto.randomUUID();
}

function createRequestId(): string {
  return globalThis.crypto?.randomUUID?.() ?? `req-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function csrfToken(): string {
  if (typeof document === "undefined") return "";
  const value = document.cookie
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.startsWith(`${CSRF_COOKIE_NAME}=`))
    ?.slice(CSRF_COOKIE_NAME.length + 1);
  if (!value) return "";
  try {
    return decodeURIComponent(value);
  } catch {
    return "";
  }
}

function headers(method: string, contentType?: string): Record<string, string> {
  const csrf = ["GET", "HEAD", "OPTIONS", "TRACE"].includes(method.toUpperCase())
    ? ""
    : csrfToken();
  return {
    "X-Request-ID": createRequestId(),
    ...(contentType ? { "Content-Type": contentType } : {}),
    ...(csrf ? { "X-CSRF-Token": csrf } : {}),
  };
}

const requestCredentials: RequestCredentials = "include";

/**
 * Best-effort recovery of an HttpOnly cookie session after a full page load.
 * A 401 here is anonymous, not an expiry event, so callers must not treat it
 * as AUTH_EXPIRED.
 */
export async function probeCookieSession(): Promise<CookieSessionProbeResult> {
  if (typeof window === "undefined") return "anonymous";
  if (cookieSessionActive) return "authenticated";
  try {
    const res = await fetch(`${API_BASE}/auth/me`, {
      method: "GET",
      credentials: requestCredentials,
      headers: headers("GET"),
    });
    if (res.status === 401) return "anonymous";
    if (!res.ok) return "unavailable";
    markCookieSessionActive();
    return "authenticated";
  } catch {
    return "unavailable";
  }
}

export async function requestJson<T>(
  method: string,
  path: string,
  body?: unknown,
  options: RequestOptions = {},
): Promise<T> {
  const requestGeneration = cookieSessionGeneration;
  const authenticatedRequest = Boolean(options.token);
  const res = await fetch(`${API_BASE}${path}`, {
    method,
    headers: {
      ...headers(method, "application/json"),
      ...(options.idempotencyKey
        ? { "Idempotency-Key": options.idempotencyKey }
        : {}),
    },
    credentials: requestCredentials,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: options.signal,
  });
  if (!res.ok) {
    throw await parseError(
      res,
      options.errorMessage ?? `${method} ${path} 失败: ${res.status}`,
      authenticatedRequest,
      requestGeneration,
    );
  }
  return (await res.json()) as T;
}

export async function requestForm<T>(
  path: string,
  form: URLSearchParams,
  options: RequestOptions = {},
): Promise<T> {
  const requestGeneration = cookieSessionGeneration;
  const authenticatedRequest = Boolean(options.token);
  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: headers("POST", "application/x-www-form-urlencoded"),
    credentials: requestCredentials,
    body: form,
    signal: options.signal,
  });
  if (!res.ok) {
    throw await parseError(
      res,
      options.errorMessage ?? `POST ${path} 失败: ${res.status}`,
      authenticatedRequest,
      requestGeneration,
    );
  }
  return (await res.json()) as T;
}

export async function requestMultipart<T>(
  path: string,
  formData: FormData,
  options: RequestOptions = {},
): Promise<T> {
  const requestGeneration = cookieSessionGeneration;
  const authenticatedRequest = Boolean(options.token);
  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: headers("POST"),
    credentials: requestCredentials,
    body: formData,
    signal: options.signal,
  });
  if (!res.ok) {
    throw await parseError(
      res,
      options.errorMessage ?? `POST ${path} 失败: ${res.status}`,
      authenticatedRequest,
      requestGeneration,
    );
  }
  return (await res.json()) as T;
}

export async function requestStream(
  path: string,
  body: unknown,
  options: RequestOptions = {},
): Promise<Response> {
  const requestGeneration = cookieSessionGeneration;
  const authenticatedRequest = Boolean(options.token);
  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: {
      ...headers("POST", "application/json"),
      ...(options.lastEventId ? { "Last-Event-ID": options.lastEventId } : {}),
      ...(options.idempotencyKey
        ? { "Idempotency-Key": options.idempotencyKey }
        : {}),
    },
    credentials: requestCredentials,
    body: JSON.stringify(body),
    signal: options.signal,
  });
  if (!res.ok) {
    throw await parseError(
      res,
      options.errorMessage ?? `POST ${path} 失败: ${res.status}`,
      authenticatedRequest,
      requestGeneration,
    );
  }
  if (!res.body) throw new Error("浏览器不支持流式响应");
  return res;
}

export async function* streamJsonEvents<T>(response: Response): AsyncGenerator<T> {
  if (!response.body) throw new Error("浏览器不支持流式响应");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  function parseFrame(frame: string): T | undefined {
    const lines = frame.split(/\r?\n/);
    const dataLines: string[] = [];
    let eventId: string | undefined;
    for (const line of lines) {
      if (line.startsWith("data:")) {
        const value = line.slice(5);
        dataLines.push(value.startsWith(" ") ? value.slice(1) : value);
      } else if (line.startsWith("id:")) {
        const value = line.slice(3);
        const candidate = value.startsWith(" ") ? value.slice(1) : value;
        if (!candidate.includes("\0")) eventId = candidate;
      }
    }
    if (!dataLines.length) return undefined;
    const parsed = JSON.parse(dataLines.join("\n")) as T;
    if (
      eventId
      && parsed !== null
      && typeof parsed === "object"
      && !Array.isArray(parsed)
      && typeof (parsed as { event_id?: unknown }).event_id !== "string"
    ) {
      return { ...parsed, event_id: eventId };
    }
    return parsed;
  }

  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() ?? "";
      for (const frame of frames) {
        const event = parseFrame(frame);
        if (event !== undefined) yield event;
      }
      if (done) break;
    }

    const event = parseFrame(buffer);
    if (event !== undefined) yield event;
  } finally {
    reader.releaseLock();
  }
}

export async function apiGet<T>(path: string, token?: string, signal?: AbortSignal): Promise<T> {
  return requestJson<T>("GET", path, undefined, { token, signal });
}

export async function apiPost<T>(
  path: string,
  body: unknown,
  token?: string,
  signal?: AbortSignal,
): Promise<T> {
  return requestJson<T>("POST", path, body, { token, signal });
}

export async function apiPut<T>(
  path: string,
  body: unknown,
  token?: string,
): Promise<T> {
  return requestJson<T>("PUT", path, body, { token });
}

export async function apiPatch<T>(
  path: string,
  body: unknown,
  token?: string,
): Promise<T> {
  return requestJson<T>("PATCH", path, body, { token });
}

export async function apiDelete(
  path: string,
  token?: string,
  signal?: AbortSignal,
): Promise<void> {
  const requestGeneration = cookieSessionGeneration;
  const res = await fetch(`${API_BASE}${path}`, {
    method: "DELETE",
    headers: headers("DELETE"),
    credentials: requestCredentials,
    signal,
  });
  if (!res.ok) {
    throw await parseError(
      res,
      `DELETE ${path} 失败: ${res.status}`,
      Boolean(token),
      requestGeneration,
    );
  }
}

export async function apiDeleteJson<T>(
  path: string,
  token?: string,
  signal?: AbortSignal,
): Promise<T> {
  return requestJson<T>("DELETE", path, undefined, { token, signal });
}
