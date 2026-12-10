"use client";

import { useState } from "react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Disclosure } from "@/components/ui/disclosure";
import { reparseAllDocuments, updateKnowledgeBase } from "@/lib/api/domains/knowledge-bases";
import type { KnowledgeBase, RedactionAllowlist } from "@/lib/api/types";
import {
  RedactionAllowlistFields,
  cleanAllowlist,
  withAllowlistDefaults,
} from "@/features/settings/redaction-allowlist-fields";

/** Owner-only: which corporate contact details this knowledge base keeps verbatim (Q-01). */
export function RedactionAllowlistPanel({
  token,
  knowledgeBase,
  onSaved,
}: {
  token: string;
  knowledgeBase: KnowledgeBase;
  onSaved: () => Promise<void> | void;
}) {
  const [draft, setDraft] = useState<RedactionAllowlist>(() => withAllowlistDefaults(knowledgeBase.redaction_allowlist));
  const [saving, setSaving] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [reparsing, setReparsing] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const count = Object.values(cleanAllowlist(draft)).reduce((total, items) => total + items.length, 0);

  async function save() {
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const saved = await updateKnowledgeBase(token, knowledgeBase.id, { redaction_allowlist: cleanAllowlist(draft) });
      setDraft(withAllowlistDefaults(saved.redaction_allowlist));
      await onSaved();
      setNotice("白名单已保存。已入库的版本仍是旧的脱敏结果，重新解析后才会生效。");
    } catch (err) {
      setError(err instanceof Error ? err.message : "白名单保存失败");
    } finally {
      setSaving(false);
    }
  }

  async function reparseAll() {
    setReparsing(true);
    setError("");
    setNotice("");
    try {
      const result = await reparseAllDocuments(token, knowledgeBase.id);
      setConfirmOpen(false);
      setNotice(
        `已为 ${result.queued} 份文档创建重新解析任务${result.skipped ? `，${result.skipped} 份无法重新解析已跳过` : ""}。新版本按发布策略生效。`,
      );
      await onSaved();
    } catch (err) {
      setError(err instanceof Error ? err.message : "重新解析任务创建失败");
    } finally {
      setReparsing(false);
    }
  }

  return (
    <Disclosure
      variant="card"
      title="脱敏白名单"
      meta={count ? `${count} 项` : "未设置"}
      aria-label="脱敏白名单"
      bodyClassName="space-y-3"
    >
      <p className="text-xs leading-relaxed text-slate-600">
        白名单内的公司邮箱域名、内网网段、服务电话和服务账号在解析时保留原文；其余隐私信息照常脱敏，并自动叠加平台默认白名单。
      </p>
      <RedactionAllowlistFields idPrefix={`kb-allowlist-${knowledgeBase.id}`} value={draft} onChange={setDraft} disabled={saving} />
      {error ? <Alert variant="error">{error}</Alert> : null}
      {notice ? <Alert variant="success">{notice}</Alert> : null}
      <div className="flex flex-wrap gap-2">
        <Button type="button" size="sm" onClick={() => void save()} disabled={saving}>
          {saving ? "保存中…" : "保存白名单"}
        </Button>
        <Button type="button" size="sm" variant="secondary" onClick={() => setConfirmOpen(true)} disabled={saving || reparsing}>
          按当前白名单重新解析全部文档
        </Button>
      </div>
      <ConfirmDialog
        open={confirmOpen}
        title="重新解析全部文档"
        description="每份在用文档都会生成一个新版本并重新建立索引，会产生 embedding 费用。验收后发布的知识库需要逐个验收新版本。"
        confirmLabel="开始重新解析"
        busy={reparsing}
        onConfirm={() => void reparseAll()}
        onClose={() => setConfirmOpen(false)}
      />
    </Disclosure>
  );
}
