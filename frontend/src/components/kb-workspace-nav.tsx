"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState } from "react";
import { useKbWorkspace } from "@/components/kb-workspace-context";
import { Button, ButtonLink } from "@/components/ui/button";
import { DropdownMenu, dropdownItemClassName } from "@/components/ui/dropdown-menu";

type WorkspaceNavItem = { segment: "documents" | "jobs" | "permissions" | "graph"; label: string };

const workspaceItems: WorkspaceNavItem[] = [
  { segment: "documents", label: "文档" },
  { segment: "jobs", label: "处理记录" },
  { segment: "permissions", label: "成员" },
];

export function KbWorkspaceNav() {
  const pathname = usePathname();
  const { knowledgeBase } = useKbWorkspace();
  const [copied, setCopied] = useState(false);
  if (!knowledgeBase) return null;
  const kbId = knowledgeBase.id;
  const visibleWorkspaceItems = workspaceItems.filter(
    (item) => item.segment !== "permissions" || knowledgeBase.can_manage_members,
  );
  const enabledTools = new Set(knowledgeBase.enabled_tools);
  if (enabledTools.has("graph")) visibleWorkspaceItems.push({ segment: "graph", label: "图谱" });

  async function copyId() {
    await navigator.clipboard.writeText(kbId);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1600);
  }

  return (
    <div className="flex flex-col gap-3 border-b border-slate-200 pb-4 lg:flex-row lg:items-end lg:justify-between">
      <nav
        aria-label="知识库工作区"
        className="flex max-w-full gap-1 overflow-x-auto py-0.5"
      >
        {visibleWorkspaceItems.map((item) => {
          const href = `/kb/${kbId}/${item.segment}`;
          const active = pathname === href;
          return (
            <Link
              key={item.segment}
              href={href}
              aria-current={active ? "page" : undefined}
              className={`flex min-h-9 shrink-0 items-center rounded-lg px-3 text-sm font-medium transition-colors focus-visible:-outline-offset-2 ${
                active
                  ? "bg-brand-50 text-brand-700"
                  : "text-slate-600 hover:bg-slate-100 hover:text-slate-950"
              }`}
            >
              {item.label}
            </Link>
          );
        })}
      </nav>
      <div className="flex flex-wrap items-center gap-2">
        <ButtonLink href={`/?kb=${encodeURIComponent(kbId)}`} size="sm">
          在工作台打开
        </ButtonLink>
        {enabledTools.has("retrieval_debug") || enabledTools.has("evaluation") ? (
          <DropdownMenu
            ariaLabel="知识库工具"
            className="w-40"
            trigger={<Button type="button" variant="secondary" size="sm">工具</Button>}
          >
            {enabledTools.has("retrieval_debug") ? <Link role="menuitem" className={dropdownItemClassName} href={`/debug?kb=${encodeURIComponent(kbId)}`}>检索调试</Link> : null}
            {enabledTools.has("evaluation") ? <Link role="menuitem" className={dropdownItemClassName} href={`/eval?kb=${encodeURIComponent(kbId)}`}>检索评测</Link> : null}
          </DropdownMenu>
        ) : null}
        <DropdownMenu
          ariaLabel="知识库详情"
          className="w-72 p-3"
          trigger={<Button type="button" variant="ghost" size="sm">知识库详情</Button>}
        >
          <div>
            <p className="text-xs font-medium text-slate-700">知识库 ID</p>
            <p className="mt-1 break-all font-mono text-xs text-slate-600">{kbId}</p>
            <button role="menuitem" type="button" data-menu-keep-open onClick={() => void copyId()} className="mt-3 min-h-8 rounded-md px-2 text-xs font-medium text-brand-700 hover:bg-brand-50">
              {copied ? "已复制" : "复制 ID"}
            </button>
          </div>
        </DropdownMenu>
      </div>
    </div>
  );
}
