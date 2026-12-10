"use client";

import { createContext, useContext } from "react";
import type { KnowledgeBase } from "@/lib/api/types";

type KbWorkspaceContextValue = {
  knowledgeBase: KnowledgeBase | null;
  loading: boolean;
  error: string;
  refreshKnowledgeBase: () => Promise<void>;
};

const KbWorkspaceContext = createContext<KbWorkspaceContextValue | null>(null);

export function KbWorkspaceProvider({
  value,
  children,
}: {
  value: KbWorkspaceContextValue;
  children: React.ReactNode;
}) {
  return <KbWorkspaceContext.Provider value={value}>{children}</KbWorkspaceContext.Provider>;
}

export function useKbWorkspace(): KbWorkspaceContextValue {
  const context = useContext(KbWorkspaceContext);
  if (!context) {
    throw new Error("useKbWorkspace 必须在 KbWorkspaceProvider 中使用");
  }
  return context;
}
