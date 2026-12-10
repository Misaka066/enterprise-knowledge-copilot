import { describe, expect, it } from "vitest";
import {
  apiConnectOrigin,
  buildContentSecurityPolicy,
} from "../config/security";

describe("frontend security headers", () => {
  it("allows the configured absolute API origin in connect-src", () => {
    const policy = buildContentSecurityPolicy(
      "http://127.0.0.1:8300/api/v1",
    );

    expect(policy).toContain("connect-src 'self' http://127.0.0.1:8300");
    expect(policy).not.toContain("http://127.0.0.1:8000");
  });

  it("keeps relative API paths same-origin and rejects non-http schemes", () => {
    expect(apiConnectOrigin("/api/v1")).toBeNull();
    expect(apiConnectOrigin("javascript:alert(1)")).toBeNull();
    expect(buildContentSecurityPolicy("/api/v1")).toContain(
      "connect-src 'self'",
    );
  });

  it("allows eval only for the Next.js development runtime", () => {
    expect(buildContentSecurityPolicy("/api/v1", "development")).toContain(
      "script-src 'self' 'unsafe-inline' 'unsafe-eval'",
    );
    expect(buildContentSecurityPolicy("/api/v1", "production")).not.toContain(
      "unsafe-eval",
    );
  });
});
