import { describe, expect, it, vi } from "vitest";
import AgentRedirect from "./page";

const redirect = vi.hoisted(() => vi.fn(() => { throw new Error("redirect"); }));

vi.mock("next/navigation", () => ({ redirect }));

describe("Agent legacy route", () => {
  it("preserves the selected knowledge base and draft while redirecting", async () => {
    await expect(AgentRedirect({ searchParams: Promise.resolve({ kb: "kb-1", q: "创建工单" }) })).rejects.toThrow("redirect");
    expect(redirect).toHaveBeenCalledWith("/?kb=kb-1&q=%E5%88%9B%E5%BB%BA%E5%B7%A5%E5%8D%95");
  });
});
