import { describe, expect, it, vi } from "vitest";
import KnowledgeBaseChatRedirect from "./page";

const redirect = vi.hoisted(() => vi.fn(() => { throw new Error("redirect"); }));

vi.mock("next/navigation", () => ({ redirect }));

describe("Knowledge base chat legacy route", () => {
  it("preserves the selected knowledge base and draft while redirecting", async () => {
    await expect( KnowledgeBaseChatRedirect({
      params: Promise.resolve({ id: "kb-1" }),
      searchParams: Promise.resolve({ q: "报销期限" }),
    })).rejects.toThrow("redirect");
    expect(redirect).toHaveBeenCalledWith("/?kb=kb-1&q=%E6%8A%A5%E9%94%80%E6%9C%9F%E9%99%90");
  });
});
