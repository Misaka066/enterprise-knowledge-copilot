"use client";

import { FormEvent, useEffect, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { HelpTip } from "@/components/ui/help-tip";
import { Input, Select } from "@/components/ui/input";
import { ModalDialog } from "@/components/ui/modal-dialog";
import { Checkbox } from "@/components/ui/toggle";
import type { CleaningPreviewOptions, ParserProfile, ReparseOptions } from "@/lib/api/domains/documents";
import type { CleaningPreview, DocumentCleaningOptions, DocumentProcessingSummary } from "@/lib/api/types";

export const CHUNK_MAX_TOKENS_RANGE = [64, 4000] as const;
export const CHUNK_OVERLAP_TOKENS_MAX = 500;
// Mirrors the backend default (settings.chunk_max_tokens) used when only the
// overlap is given; the server re-validates against its real default.
export const DEFAULT_CHUNK_MAX_TOKENS = 500;

const chunkingPresets = [
  { id: "standard", label: "标准文档", maxTokens: 500, overlapTokens: 80, summary: "500 / 80" },
  { id: "faq", label: "短问答 FAQ", maxTokens: 300, overlapTokens: 40, summary: "300 / 40" },
  { id: "policy", label: "长制度 / 手册", maxTokens: 800, overlapTokens: 80, summary: "800 / 80" },
  { id: "strict", label: "纯小节无重叠", maxTokens: 500, overlapTokens: 0, summary: "500 / 0" },
] as const;

const profileOptions: Array<{ value: ParserProfile; label: string; hint: string }> = [
  { value: "auto", label: "自动", hint: "按页面复杂度选择解析引擎" },
  { value: "fast", label: "快速", hint: "原生解析，适合纯文本" },
  { value: "balanced", label: "平衡", hint: "默认推荐" },
  { value: "high_accuracy", label: "高精度", hint: "复杂版式与扫描件" },
  { value: "mineru_pipeline", label: "MinerU 流水线", hint: "需要 MinerU 服务" },
  { value: "mineru_vlm", label: "MinerU VLM", hint: "需要 MinerU 服务" },
];

export type ReparseSubmission = { parserProfile: ParserProfile } & ReparseOptions;

type ReparseDialogProps = {
  open: boolean;
  filename: string;
  currentOptions?: DocumentProcessingSummary | null;
  /** Rules the version currently uses; pre-fills the cleaning controls. */
  currentCleaning?: (Partial<DocumentCleaningOptions> & { keep_count?: number }) | null;
  defaultProfile?: ParserProfile;
  busy: boolean;
  error?: string;
  onClose: () => void;
  onSubmit: (submission: ReparseSubmission) => void;
  /** Owner-only cleaning preview; omitted when the caller cannot preview. */
  onPreviewCleaning?: (options: CleaningPreviewOptions) => Promise<CleaningPreview>;
};

export function validateChunking(
  maxTokens: string,
  overlapTokens: string,
  fallbackMaxTokens: number = DEFAULT_CHUNK_MAX_TOKENS,
): { error?: string; options: ReparseOptions } {
  const options: ReparseOptions = {};
  const trimmedMax = maxTokens.trim();
  const trimmedOverlap = overlapTokens.trim();
  if (!trimmedMax && !trimmedOverlap) return { options };
  if (trimmedMax) {
    const value = Number(trimmedMax);
    if (!Number.isInteger(value) || value < CHUNK_MAX_TOKENS_RANGE[0] || value > CHUNK_MAX_TOKENS_RANGE[1]) {
      return { error: `片段长度需为 ${CHUNK_MAX_TOKENS_RANGE[0]}–${CHUNK_MAX_TOKENS_RANGE[1]} 之间的整数`, options };
    }
    options.chunkMaxTokens = value;
  }
  if (trimmedOverlap) {
    const value = Number(trimmedOverlap);
    const ceiling = Math.min(CHUNK_OVERLAP_TOKENS_MAX, Math.floor((options.chunkMaxTokens ?? fallbackMaxTokens) / 2));
    if (!Number.isInteger(value) || value < 0 || value > ceiling) {
      return { error: `重叠长度需为 0–${ceiling} 之间的整数（不超过片段长度的一半）`, options };
    }
    options.chunkOverlapTokens = value;
  }
  return { options };
}

/**
 * Only the cleaning fields the owner actually changed travel with the request:
 * the server keeps the rest of the document's rules, so toggling the page-edge
 * rule never drops blocks kept earlier, and an untouched dialog sends nothing.
 */
export function cleaningChanges(
  current: Partial<DocumentCleaningOptions> | null | undefined,
  removeRepeatedEdges: boolean,
  keepHashes: string[],
  keepEdited: boolean,
): Pick<ReparseOptions, "removeRepeatedEdges" | "keepHashes"> {
  const changes: Pick<ReparseOptions, "removeRepeatedEdges" | "keepHashes"> = {};
  if ((current?.remove_repeated_edges ?? true) !== removeRepeatedEdges) changes.removeRepeatedEdges = removeRepeatedEdges;
  if (keepEdited) changes.keepHashes = [...new Set(keepHashes)].sort();
  return changes;
}

export function ReparseDialog({
  open,
  filename,
  currentOptions,
  currentCleaning,
  defaultProfile = "balanced",
  busy,
  error = "",
  onClose,
  onSubmit,
  onPreviewCleaning,
}: ReparseDialogProps) {
  const titleId = useId();
  const [profile, setProfile] = useState<ParserProfile>(defaultProfile);
  const [maxTokens, setMaxTokens] = useState("");
  const [overlapTokens, setOverlapTokens] = useState("");
  const [removeRepeatedEdges, setRemoveRepeatedEdges] = useState(true);
  const [keepHashes, setKeepHashes] = useState<string[]>([]);
  const [keepEdited, setKeepEdited] = useState(false);
  const [preview, setPreview] = useState<CleaningPreview | null>(null);
  const [previewBusy, setPreviewBusy] = useState(false);
  const [localError, setLocalError] = useState("");

  useEffect(() => {
    if (!open) return;
    setProfile(defaultProfile);
    setMaxTokens(currentOptions?.chunking ? String(currentOptions.chunking.max_tokens) : "");
    setOverlapTokens(currentOptions?.chunking ? String(currentOptions.chunking.overlap_tokens) : "");
    setRemoveRepeatedEdges(currentCleaning?.remove_repeated_edges ?? true);
    setKeepHashes([...(currentCleaning?.keep_hashes ?? [])]);
    setKeepEdited(false);
    setPreview(null);
    setLocalError("");
  }, [currentCleaning, currentOptions, defaultProfile, open]);

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const { error: validationError, options } = validateChunking(
      maxTokens,
      overlapTokens,
      currentOptions?.chunking?.max_tokens ?? DEFAULT_CHUNK_MAX_TOKENS,
    );
    if (validationError) {
      setLocalError(validationError);
      return;
    }
    setLocalError("");
    onSubmit({
      parserProfile: profile,
      ...options,
      ...cleaningChanges(currentCleaning, removeRepeatedEdges, keepHashes, keepEdited),
    });
  }

  async function runPreview() {
    if (!onPreviewCleaning || previewBusy) return;
    setPreviewBusy(true);
    setLocalError("");
    try {
      // Omitted fields keep the document's current rules server-side, so an
      // untouched keep list is not sent; the profile chosen in the dialog is
      // previewed with when it is a native one.
      const result = await onPreviewCleaning(
        keepEdited
          ? { removeRepeatedEdges, keepHashes, parserProfile: profile }
          : { removeRepeatedEdges, parserProfile: profile },
      );
      setPreview(result);
      // The version summary only carries a count; the preview returns the
      // hashes the document really keeps, so the checkboxes reflect them.
      if (!keepEdited) setKeepHashes([...result.current_options.keep_hashes]);
    } catch (caught) {
      setLocalError(caught instanceof Error ? caught.message : "清洗预览失败");
    } finally {
      setPreviewBusy(false);
    }
  }

  function toggleKeep(hash: string, keep: boolean) {
    setKeepEdited(true);
    setKeepHashes((current) => (keep ? [...new Set([...current, hash])] : current.filter((item) => item !== hash)));
  }

  const message = localError || error;

  return (
    <ModalDialog
      open={open}
      busy={busy}
      labelledBy={titleId}
      maxWidthClass="w-[min(92vw,36rem)]"
      onClose={onClose}
    >
      <form onSubmit={handleSubmit} className="p-5 sm:p-6">
        <h2 id={titleId} className="text-lg font-semibold text-slate-950">重新解析</h2>
        <p className="mt-2 text-sm leading-relaxed text-slate-600 [overflow-wrap:anywhere]">
          将为 <strong className="font-semibold text-slate-950">{filename}</strong> 生成新的候选版本；已发布内容在新版本通过治理与发布前不会改变。
        </p>
        <div className="mt-4">
          <Select
            id={`${titleId}-profile`}
            label="解析配置"
            tooltip="决定提取文档文字、标题与表格的引擎深度。纯文本选「快速」，常规文档选「自动」或「平衡」，扫描件或复杂多栏排版选「高精度」或 MinerU。"
            value={profile}
            disabled={busy}
            onChange={(event) => setProfile(event.target.value as ParserProfile)}
          >
            {profileOptions.map((option) => (
              <option key={option.value} value={option.value}>{option.label} — {option.hint}</option>
            ))}
          </Select>
        </div>
        <fieldset className="mt-4 min-w-0 space-y-3">
          <legend className="text-xs font-medium text-slate-700">文档级分段参数（留空沿用{currentOptions?.chunking ? "该文档当前设置" : "全局默认"}）</legend>
          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="分段场景模板">
            {chunkingPresets.map((preset) => {
              const active = maxTokens === String(preset.maxTokens) && overlapTokens === String(preset.overlapTokens);
              return (
                <button
                  key={preset.id}
                  type="button"
                  disabled={busy}
                  onClick={() => {
                    setMaxTokens(String(preset.maxTokens));
                    setOverlapTokens(String(preset.overlapTokens));
                    setLocalError("");
                  }}
                  className={`rounded-md border px-2.5 py-1 text-xs transition-colors disabled:opacity-50 ${
                    active
                      ? "border-brand-500 bg-brand-50 font-medium text-brand-700"
                      : "border-slate-200 bg-slate-50/70 text-slate-700 hover:border-slate-300 hover:bg-slate-100"
                  }`}
                >
                  {preset.label} <span className="font-mono text-[11px] opacity-75">{preset.summary}</span>
                </button>
              );
            })}
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <Input
              label="片段长度（token）"
              tooltip="同一小节过长时，单个切片允许的最大字数上限（约 1 个汉字 ≈ 1 token，4 个英文字符 ≈ 1 token）。标题与表格边界始终优先，短小节不会被强行合并。"
              inputMode="numeric"
              value={maxTokens}
              placeholder="例如 300（FAQ）或 800（长制度）"
              disabled={busy}
              onChange={(event) => setMaxTokens(event.target.value)}
              helperText={`${CHUNK_MAX_TOKENS_RANGE[0]}–${CHUNK_MAX_TOKENS_RANGE[1]}`}
            />
            <Input
              label="相邻片段重叠（token）"
              tooltip="仅在同一小节超长被拆分时生效：下一块开头保留上一块末尾约多少 token 的整句衔接，防止句子在边界处断裂（系统会自动约束上限并吸收过短尾残片）。跨小节不会重叠；若需带回同小节前置条件，可在系统设置开启「同章节邻段补充」。"
              inputMode="numeric"
              value={overlapTokens}
              placeholder="例如 80"
              disabled={busy}
              onChange={(event) => setOverlapTokens(event.target.value)}
              helperText={`0–${CHUNK_OVERLAP_TOKENS_MAX}，且不超过片段长度一半`}
            />
          </div>
          <p className="text-xs leading-5 text-slate-500">不确定数值时可直接点选上方场景模板。</p>
        </fieldset>
        <fieldset className="mt-4 min-w-0 space-y-3">
          <legend className="text-xs font-medium text-slate-700">清洗规则</legend>
          <div className="flex items-start gap-2.5 text-sm text-slate-800">
            <Checkbox
              id={`${titleId}-edges`}
              className="mt-0.5"
              checked={removeRepeatedEdges}
              disabled={busy}
              onChange={(event) => setRemoveRepeatedEdges(event.target.checked)}
            />
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-1">
                <label htmlFor={`${titleId}-edges`} className="cursor-pointer font-medium">
                  移除跨页重复的页眉/页脚
                </label>
                <HelpTip
                  label="移除跨页重复的页眉/页脚"
                  content="自动识别至少出现在 2 页且超过半数页面边缘的重复短文字（如保密声明、页码栏），避免它们污染搜索结果。表格、代码与图片永远不会被移除，页面不会被清空。"
                />
              </div>
            </div>
          </div>
          {onPreviewCleaning ? (
            <div className="flex flex-wrap items-center gap-2">
              <Button type="button" variant="secondary" size="sm" loading={previewBusy} disabled={busy} onClick={runPreview}>预览清洗影响</Button>
              {preview ? (
                <span className="min-w-0 text-xs text-slate-600 [overflow-wrap:anywhere]" data-testid="cleaning-preview-summary">
                  现规则移除 {preview.removed_now} 块，新规则将移除 {preview.removed_after} 块{preview.changed ? "，正文将发生变化" : "，正文不变"}{preview.parser_mismatch ? `（预览按 ${preview.parser_name} / ${preview.parser_profile} 解析，与该版本的解析方式不同，仅供参考）` : ""}
                </span>
              ) : null}
            </div>
          ) : null}
          {preview && preview.blocks.length ? (
            <ul className="max-h-48 space-y-2 overflow-y-auto rounded-lg border border-slate-200 p-2" aria-label="清洗影响的片段">
              {preview.blocks.map((block) => {
                const kept = keepHashes.includes(block.hash);
                return (
                  <li key={`${block.hash}-${block.block_index}`} className="flex gap-3 text-xs">
                    <label className="flex shrink-0 items-start gap-1.5">
                      <Checkbox
                        className="mt-0.5"
                        checked={kept}
                        disabled={busy || !removeRepeatedEdges}
                        aria-label={`保留第 ${block.page} 页第 ${block.block_index + 1} 块`}
                        onChange={(event) => toggleKeep(block.hash, event.target.checked)}
                      />
                      <span>保留</span>
                    </label>
                    <span className="min-w-0 flex-1">
                      <span className="block text-slate-500 [overflow-wrap:anywhere]">第 {block.page} 页 · 第 {block.block_index + 1} 块{block.heading_path ? ` · ${block.heading_path}` : ""} · {block.removed_now ? "现已移除" : "现已保留"} · {removeRepeatedEdges && !kept ? "将移除" : "将保留"}</span>
                      <span className="block text-slate-800 [overflow-wrap:anywhere]">{block.snippet}</span>
                    </span>
                  </li>
                );
              })}
            </ul>
          ) : null}
          {!preview && (currentCleaning?.keep_hashes?.length || currentCleaning?.keep_count) ? (
            <p className="text-xs text-slate-600">该版本已保留 {currentCleaning?.keep_hashes?.length ?? currentCleaning?.keep_count} 个页边块；预览后可逐块调整。</p>
          ) : null}
        </fieldset>
        {message ? <p role="alert" className="mt-3 text-xs font-medium text-red-700 [overflow-wrap:anywhere]">{message}</p> : null}
        <div className="mt-6 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <Button type="button" variant="secondary" disabled={busy} onClick={onClose}>取消</Button>
          <Button type="submit" loading={busy}>提交重新解析</Button>
        </div>
      </form>
    </ModalDialog>
  );
}
