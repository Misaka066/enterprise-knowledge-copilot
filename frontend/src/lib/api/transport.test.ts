import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AUTH_EXPIRED_EVENT,
  ApiError,
  clearStoredToken,
  getStoredToken,
  probeCookieSession,
  requestJson,
  requestMultipart,
  setStoredToken,
  streamJsonEvents,
} from "./transport";

describe("API transport", () => {
  afterEach(() => {
    window.localStorage.clear();
    clearStoredToken();
    document.cookie = "ekc_csrf=; Max-Age=0; path=/";
  });

  it("uses the HttpOnly cookie session without exposing a bearer token", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }));

    await expect(requestJson("GET", "/example", undefined, { token: "cookie-session" })).resolves.toEqual({
      ok: true,
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:8000/api/v1/example",
      expect.objectContaining({
        method: "GET",
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          "X-Request-ID": expect.any(String),
        },
      }),
    );
    expect(window.localStorage.getItem("ekc_token")).toBeNull();
  });

  it("distinguishes an anonymous cookie probe from an unavailable service", async () => {
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockRejectedValueOnce(new TypeError("network unavailable"));

    await expect(probeCookieSession()).resolves.toBe("anonymous");
    await expect(probeCookieSession()).resolves.toBe("unavailable");
    await expect(probeCookieSession()).resolves.toBe("unavailable");
  });

  it("marks a successful cookie probe as an authenticated session", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ id: "user" }), { status: 200 }),
    );

    await expect(probeCookieSession()).resolves.toBe("authenticated");
    expect(getStoredToken()).toBe("cookie-session");
  });

  it("keeps the request fallback for non-JSON errors", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response("upstream unavailable", { status: 502 }),
    );

    await expect(
      requestJson("GET", "/example", undefined, { errorMessage: "读取失败" }),
    ).rejects.toEqual(new ApiError("读取失败", 502));
  });

  it("normalizes FastAPI validation details without leaking input values", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ detail: [
        { loc: ["body", "max_output_tokens"], msg: "输入值必须是 256 的倍数", type: "value_error" },
        { loc: ["body", "primary_model"], msg: "字段必填", type: "missing", input: "secret-model" },
      ] }), { status: 422 }),
    );

    await expect(requestJson("PUT", "/settings/workspace")).rejects.toEqual(
      new ApiError("body.max_output_tokens: 输入值必须是 256 的倍数；body.primary_model: 字段必填", 422),
    );
  });

  it("preserves structured API error codes for caller recovery decisions", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({
        detail: {
          code: "stream_resume_unavailable",
          message: "buffer expired",
        },
      }), { status: 409 }),
    );

    await expect(requestJson("POST", "/stream", {})).rejects.toMatchObject({
      status: 409,
      code: "stream_resume_unavailable",
      message: "buffer expired",
    });
  });

  it("clears the matching token and emits auth expiry on 401", async () => {
    setStoredToken("expired");
    const expired = vi.fn();
    window.addEventListener(AUTH_EXPIRED_EVENT, expired);
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ detail: "expired" }), { status: 401 }),
    );

    await expect(requestJson("GET", "/private", undefined, { token: "cookie-session" })).rejects.toMatchObject({ status: 401 });
    expect(getStoredToken()).toBe("");
    expect(expired).toHaveBeenCalledOnce();
    window.removeEventListener(AUTH_EXPIRED_EVENT, expired);
  });

  it("keeps the current session when a tokenless login request gets 401", async () => {
    setStoredToken("current");
    const expired = vi.fn();
    window.addEventListener(AUTH_EXPIRED_EVENT, expired);
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ detail: "账号或密码错误" }), { status: 401 }),
    );

    await expect(requestJson("POST", "/auth/login", {})).rejects.toMatchObject({ status: 401 });
    expect(getStoredToken()).toBe("cookie-session");
    expect(expired).not.toHaveBeenCalled();
    window.removeEventListener(AUTH_EXPIRED_EVENT, expired);
  });

  it("does not let a stale request 401 clear a new cookie identity", async () => {
    setStoredToken("previous");
    const expired = vi.fn();
    window.addEventListener(AUTH_EXPIRED_EVENT, expired);
    let resolveFetch: ((response: Response) => void) | undefined;
    vi.spyOn(globalThis, "fetch").mockImplementation(
      () => new Promise((resolve) => { resolveFetch = resolve; }),
    );
    const pending = requestJson("GET", "/private", undefined, { token: "cookie-session" });
    clearStoredToken();
    setStoredToken("current");
    resolveFetch?.(new Response(JSON.stringify({ detail: "expired" }), { status: 401 }));
    await expect(pending).rejects.toMatchObject({ status: 401 });
    expect(getStoredToken()).toBe("cookie-session");
    expect(expired).not.toHaveBeenCalled();
    window.removeEventListener(AUTH_EXPIRED_EVENT, expired);
  });

  it("lets the browser set multipart content type", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(new Response(JSON.stringify({ id: "doc" }), { status: 200 }));
    const form = new FormData();
    form.append("file", new Blob(["body"]), "example.txt");

    await requestMultipart("/documents", form, { token: "token" });
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.headers).toEqual({ "X-Request-ID": expect.any(String) });
    expect(init.credentials).toBe("include");
    expect(init.body).toBe(form);
  });

  it("sends the readable CSRF cookie only on unsafe requests", async () => {
    document.cookie = "ekc_csrf=csrf%2Bvalue; path=/";
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));

    await requestJson("GET", "/safe", undefined, { token: "cookie-session" });
    await requestJson("POST", "/write", {}, { token: "cookie-session" });

    expect((fetchMock.mock.calls[0][1] as RequestInit).headers).toEqual({
      "Content-Type": "application/json",
      "X-Request-ID": expect.any(String),
    });
    expect((fetchMock.mock.calls[1][1] as RequestInit).headers).toEqual({
      "Content-Type": "application/json",
      "X-CSRF-Token": "csrf+value",
      "X-Request-ID": expect.any(String),
    });
  });

  it("keeps the server request id on API errors", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ detail: "failed" }), {
        status: 500,
        headers: { "X-Request-ID": "server-request-1" },
      }),
    );

    await expect(requestJson("GET", "/example")).rejects.toMatchObject({
      status: 500,
      message: "failed",
      requestId: "server-request-1",
    });
  });

  it("sends an idempotency key on JSON requests when provided", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), { status: 200 }),
    );

    await requestJson("POST", "/document-versions/version/review", {}, {
      token: "cookie-session",
      idempotencyKey: "review-request-1",
    });

    expect((fetchMock.mock.calls[0][1] as RequestInit).headers).toMatchObject({
      "Idempotency-Key": "review-request-1",
    });
  });

  it("omits an idempotency header when the key is absent or empty", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () => new Response(JSON.stringify({ ok: true }), { status: 200 }),
    );

    await requestJson("GET", "/safe");
    await requestJson("POST", "/write", {}, { idempotencyKey: "" });

    expect((fetchMock.mock.calls[0][1] as RequestInit).headers).not.toHaveProperty("Idempotency-Key");
    expect((fetchMock.mock.calls[1][1] as RequestInit).headers).not.toHaveProperty("Idempotency-Key");
  });

  it("preserves CSRF and idempotency headers together", async () => {
    document.cookie = "ekc_csrf=csrf%2Bvalue; path=/";
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), { status: 200 }),
    );

    await requestJson("POST", "/document-versions/version/review", {}, {
      idempotencyKey: "review-request-2",
    });

    expect((fetchMock.mock.calls[0][1] as RequestInit).headers).toEqual({
      "Content-Type": "application/json",
      "X-CSRF-Token": "csrf+value",
      "Idempotency-Key": "review-request-2",
      "X-Request-ID": expect.any(String),
    });
  });

  it("parses SSE frames across chunk boundaries and flushes the final frame", async () => {
    const encoder = new TextEncoder();
    const response = new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode('data: {"type":"delta","delta":"hel'));
        controller.enqueue(encoder.encode('lo"}\n\ndata: {"type":"done"}'));
        controller.close();
      },
    }));
    const events: unknown[] = [];
    for await (const event of streamJsonEvents(response)) events.push(event);
    expect(events).toEqual([{ type: "delta", delta: "hello" }, { type: "done" }]);
  });

  it("maps the SSE id field to event_id while preserving a payload event_id", async () => {
    const response = new Response(
      [
        'id: turn-1:1\r\ndata: {"type":"delta","delta":"first"}\r\n\r\n',
        'id: ignored\r\ndata: {"type":"done","event_id":"turn-1:2"}\r\n\r\n',
      ].join(""),
      { headers: { "Content-Type": "text/event-stream" } },
    );
    const events: Array<{ event_id?: string }> = [];
    for await (const event of streamJsonEvents<{ event_id?: string }>(response)) {
      events.push(event);
    }
    expect(events).toEqual([
      { type: "delta", delta: "first", event_id: "turn-1:1" },
      { type: "done", event_id: "turn-1:2" },
    ]);
  });

  it("surfaces malformed SSE payloads instead of swallowing the stream error", async () => {
    const response = new Response('data: {not-json}\n\n', {
      headers: { "Content-Type": "text/event-stream" },
    });
    async function read() {
      for await (const _event of streamJsonEvents(response)) {
        // Consume the generator so parsing failures reach the caller.
      }
    }
    await expect(read()).rejects.toBeInstanceOf(SyntaxError);
  });
});
