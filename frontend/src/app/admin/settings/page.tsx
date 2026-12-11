"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useAppSession } from "@/components/app-session-provider";
import {
  useUnsavedChanges,
  useUnsavedChangesOwner,
} from "@/components/unsaved-changes-provider";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/page-header";
import { SectionTabs } from "@/components/ui/section-tabs";
import { Skeleton } from "@/components/ui/skeleton";
import { AdvancedSettingsTab } from "@/features/settings/AdvancedSettingsTab";
import { CostReportTab } from "@/features/settings/CostReportTab";
import { ProviderConnectionsTab } from "@/features/settings/ProviderConnectionsTab";
import { WorkspacePolicyTab } from "@/features/settings/WorkspacePolicyTab";
import { platformSettingsError } from "@/features/settings/settings-drafts";
import { usePlatformSettings } from "@/features/settings/use-platform-settings";
import { useProviderConnections } from "@/features/settings/use-provider-connections";
import { useWorkspacePolicy } from "@/features/settings/use-workspace-policy";

type Section = "models" | "retrieval" | "policy" | "budget";

const sections: Array<{ id: Section; label: string }> = [
  { id: "models", label: "模型与连接" },
  { id: "retrieval", label: "检索策略" },
  { id: "policy", label: "AI 策略" },
  { id: "budget", label: "预算与用量" },
];

export default function AdminSettingsPage() {
  const router = useRouter();
  const session = useAppSession();
  const { confirmNavigation } = useUnsavedChanges();
  const [section, setSection] = useState<Section>("models");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const isAdmin = session.user?.role === "admin" && !session.user?.is_demo;
  const providers = useProviderConnections(session.token, { connections: isAdmin, prices: isAdmin });
  const platform = usePlatformSettings(session.token, session.user?.id ?? "", isAdmin);
  const policy = useWorkspacePolicy(session.token, session.currentWorkspaceId, session.user?.id ?? "");
  const busy = platform.saving || policy.saving;
  const dirty = platform.dirty || policy.dirty;
  const conflict = platform.conflict || policy.conflict;
  const platformError = platform.dirty ? platformSettingsError(platform.draft) : "";
  const validationError = policy.validationError || platformError;

  useUnsavedChangesOwner("admin-settings", dirty);

  useEffect(() => {
    const blockNavigation = (event: BeforeUnloadEvent) => {
      if (!dirty) return;
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", blockNavigation);
    return () => window.removeEventListener("beforeunload", blockNavigation);
  }, [dirty]);

  useEffect(() => {
    let currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    const guardBackNavigation = () => {
      if (!dirty || confirmNavigation()) {
        currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
        return;
      }
      window.history.pushState(null, "", currentUrl);
      router.replace(currentUrl, { scroll: false });
    };
    window.addEventListener("popstate", guardBackNavigation);
    return () => window.removeEventListener("popstate", guardBackNavigation);
  }, [confirmNavigation, dirty, router]);

  async function saveChanges() {
    if (!dirty) return;
    if (validationError) {
      setError(validationError);
      return;
    }
    setError("");
    setNotice("");
    try {
      await Promise.all([
        ...(platform.dirty ? [platform.save()] : []),
        ...(policy.dirty ? [policy.save()] : []),
      ]);
      setNotice("设置已保存。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "设置保存失败");
    }
  }

  if (session.status === "loading") return <main className="app-page"><Skeleton className="h-80 w-full rounded-lg" /></main>;
  if (!isAdmin) return <main className="app-page app-page--narrow"><PageHeader title="系统设置" /><Alert variant="error" className="mt-6">403 权限不足。系统设置只对平台管理员开放。</Alert></main>;

  const showSaveBar = dirty || conflict || busy;
  return (
    <main className={`app-page space-y-5 ${showSaveBar ? "pb-24" : ""}`}>
      <PageHeader title="系统设置" description="配置平台连接、检索策略、AI 策略与用量保护。" />
      {error ? <Alert variant="error">{error}</Alert> : null}
      {notice ? <Alert variant="success" dismissible>{notice}</Alert> : null}
      {conflict ? <Alert variant="warning" title="设置版本冲突">
        <p>服务器上的设置已变化。请先选择保留本地修改或使用服务器版本，再继续保存。</p>
        <div className="mt-3 flex flex-wrap gap-2">
          <Button type="button" size="sm" onClick={() => { if (platform.conflict) platform.restoreLocal(); if (policy.conflict) policy.restoreLocal(); }}>保留本地修改</Button>
          <Button type="button" size="sm" variant="secondary" onClick={() => { if (platform.conflict) platform.useServer(); if (policy.conflict) policy.useServer(); }}>使用服务器版本</Button>
        </div>
      </Alert> : null}
      <SectionTabs
        label="系统设置分类"
        items={sections}
        value={section}
        onChange={(next) => setSection(next as Section)}
      />
      <section className="min-w-0">
        {section === "models" ? <ProviderConnectionsTab token={session.token} onError={setError} onNotice={setNotice} /> : null}
        {section === "retrieval" && platform.draft ? <AdvancedSettingsTab draft={platform.draft} connections={providers.connections} onChange={platform.setDraft} /> : null}
        {section === "policy" && policy.policy ? <WorkspacePolicyTab policy={policy.policy} connections={providers.connections} platformFallbackRoutes={platform.draft?.llm_fallback_routes} canEdit isPlatformAdmin validationError={policy.validationError} update={policy.update} /> : null}
        {section === "budget" && policy.policy ? <CostReportTab policy={policy.policy} costs={policy.costs} total={policy.costTotal} /> : null}
        {(section === "retrieval" && !platform.draft) || (section !== "retrieval" && section !== "models" && !policy.policy) ? <Skeleton className="h-72 w-full rounded-lg" /> : null}
      </section>
      {showSaveBar ? <div className="sticky bottom-3 z-20 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-brand-200 bg-white p-3.5 shadow-elevated lg:bottom-4">
        <p className="text-xs font-medium text-slate-700">{busy ? "正在保存设置…" : conflict ? "服务器上的设置已变化，请先撤销或刷新后再保存。" : validationError ? validationError : "存在未保存的修改。"}</p>
        <div className="flex gap-2">
          <Button type="button" size="sm" variant="secondary" disabled={!dirty || busy} onClick={() => { platform.reset(); policy.reset(); }}>撤销修改</Button>
          <Button type="button" size="sm" disabled={!dirty || busy || conflict || Boolean(validationError)} loading={busy} onClick={() => void saveChanges()}>保存</Button>
        </div>
      </div> : null}
    </main>
  );
}
