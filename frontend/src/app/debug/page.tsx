"use client";

import Link from "next/link";
import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { debugRetrieval } from "@/lib/api/domains/eval";
import { listKnowledgeBases } from "@/lib/api/domains/knowledge-bases";
import type { Candidate, KnowledgeBase } from "@/lib/api/types";
import { useAppSession } from "@/components/app-session-provider";
import { PageHeader } from "@/components/ui/page-header";
import { Input, Select } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { ListSkeleton } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/ui/empty-state";
import { Drawer } from "@/components/ui/drawer";

function formatScore(value: number) {
  return Number.isFinite(value) ? value.toFixed(4) : "0.0000";
}

function isAbortError(error: unknown) {
  return error instanceof DOMException && error.name === "AbortError"
    || error instanceof Error && error.name === "AbortError";
}

function CandidateDetail({ item }: { item: Candidate }) {
  return (
    <div className="min-w-0 space-y-5 p-4 [overflow-wrap:anywhere] sm:p-5">
      <div className="border-b border-slate-200 pb-4">
        <p className="text-sm font-semibold text-slate-950">{item.heading_path || "无标题层级"}</p>
        <p className="mt-1 text-xs text-slate-600">Chunk {item.seq}{item.page_from ? "，第 " + item.page_from + (item.page_to > item.page_from ? "-" + item.page_to : "") + " 页" : ""}</p>
      </div>
      <p className="whitespace-pre-wrap text-sm leading-6 text-slate-700">{item.snippet}</p>
      <dl className="grid grid-cols-2 border-y border-slate-200 text-sm">
        <div className="border-b border-r border-slate-200 px-3 py-3"><dt className="text-xs text-slate-600">融合分数</dt><dd className="mt-1 font-mono font-medium text-brand-700">{formatScore(item.fusion_score)}</dd></div>
        <div className="border-b border-slate-200 px-3 py-3"><dt className="text-xs text-slate-600">向量分数</dt><dd className="mt-1 font-mono font-medium text-slate-950">{formatScore(item.vector_score)}</dd></div>
        <div className="border-r border-slate-200 px-3 py-3"><dt className="text-xs text-slate-600">关键词分数</dt><dd className="mt-1 font-mono font-medium text-slate-950">{formatScore(item.keyword_score)}</dd></div>
        <div className="px-3 py-3"><dt className="text-xs text-slate-600">重排分数</dt><dd className="mt-1 font-mono font-medium text-slate-950">{formatScore(item.rerank_score)}</dd></div>
      </dl>
      <dl className="space-y-3 text-xs text-slate-700">
        <div><dt className="text-slate-500">块类型</dt><dd className="mt-1">{item.block_type || "text"}</dd></div>
        <div><dt className="text-slate-500">解析器</dt><dd className="mt-1">{item.parser_name || "native"}，置信度 {Math.round((item.parse_confidence ?? 1) * 100)}%</dd></div>
        {item.source_ref ? <div><dt className="text-slate-500">来源</dt><dd className="mt-1">{item.source_ref}</dd></div> : null}
      </dl>
    </div>
  );
}

export default function DebugPage() {
  const session = useAppSession();
  const token = session.token;
  const workspaceId = session.currentWorkspaceId;
  const [kbs, setKbs] = useState<KnowledgeBase[]>([]);
  const [kbId, setKbId] = useState("");
  const [query, setQuery] = useState("");
  const [topK, setTopK] = useState("8");
  const [results, setResults] = useState<Candidate[]>([]);
  const [selectedChunkId, setSelectedChunkId] = useState("");
  const [mobileDetailOpen, setMobileDetailOpen] = useState(false);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const contextKeyRef = useRef(workspaceId + ":" + kbId + ":" + query.trim());
  contextKeyRef.current = workspaceId + ":" + kbId + ":" + query.trim();
  const kbController = useRef<AbortController | null>(null);
  const queryController = useRef<AbortController | null>(null);

  const selected = useMemo(
    () => results.find((item) => item.chunk_id === selectedChunkId) ?? results[0] ?? null,
    [results, selectedChunkId],
  );

  useEffect(() => {
    kbController.current?.abort();
    queryController.current?.abort();
    const controller = new AbortController();
    kbController.current = controller;
    setKbs([]);
    setKbId("");
    setResults([]);
    setSelectedChunkId("");
    setMobileDetailOpen(false);
    setError("");
    setLoading(false);
    if (!token || !workspaceId) return () => controller.abort();
    const initialKb = new URLSearchParams(window.location.search).get("kb") ?? "";
    listKnowledgeBases(token, { workspaceId }, controller.signal)
      .then((items) => {
        if (!contextKeyRef.current.startsWith(workspaceId + ":")) return;
        setKbs(items);
        setKbId(items.some((item) => item.id === initialKb) ? initialKb : items[0]?.id ?? "");
      })
      .catch((err) => {
        if (!isAbortError(err) && contextKeyRef.current.startsWith(workspaceId + ":")) {
          setError(err instanceof Error ? err.message : "知识库加载失败");
        }
      });
    return () => controller.abort();
  }, [token, workspaceId]);

  function handleKbChange(nextKbId: string) {
    contextKeyRef.current = workspaceId + ":" + nextKbId + ":" + query.trim();
    queryController.current?.abort();
    setKbId(nextKbId);
    setResults([]);
    setSelectedChunkId("");
    setMobileDetailOpen(false);
    setError("");
    setLoading(false);
  }

  function handleQueryChange(nextQuery: string) {
    contextKeyRef.current = workspaceId + ":" + kbId + ":" + nextQuery.trim();
    queryController.current?.abort();
    setQuery(nextQuery);
    setResults([]);
    setSelectedChunkId("");
    setMobileDetailOpen(false);
    setError("");
    setLoading(false);
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !kbId || !query.trim()) return;
    setLoading(true);
    setError("");
    setResults([]);
    setSelectedChunkId("");
    queryController.current?.abort();
    const controller = new AbortController();
    queryController.current = controller;
    const requestKey = workspaceId + ":" + kbId + ":" + query.trim();
    try {
      const nextResults = await debugRetrieval(token, kbId, {
        query: query.trim(),
        top_k: Number(topK) || undefined,
      }, controller.signal);
      if (contextKeyRef.current === requestKey) {
        setResults(nextResults);
        setSelectedChunkId(nextResults[0]?.chunk_id ?? "");
      }
    } catch (err) {
      if (isAbortError(err) || contextKeyRef.current !== requestKey) return;
      setError(err instanceof Error ? err.message : "检索失败");
    } finally {
      if (contextKeyRef.current === requestKey) setLoading(false);
      if (queryController.current === controller) queryController.current = null;
    }
  }

  function selectCandidate(chunkId: string) {
    setSelectedChunkId(chunkId);
    if (window.matchMedia("(max-width: 1023px)").matches) setMobileDetailOpen(true);
  }

  useEffect(() => () => {
    kbController.current?.abort();
    queryController.current?.abort();
  }, []);

  if (!token) {
    return (
      <main className="app-page app-page--narrow">
        <PageHeader title="检索调试" />
        <Alert variant="warning" className="mt-6">
          您当前未登录，请先
          <Link href="/login" className="mx-1 font-semibold text-brand-600 underline hover:text-brand-700">登录系统</Link>
          以开启检索调试。
        </Alert>
      </main>
    );
  }

  return (
    <main className="app-page space-y-5">
      <PageHeader title="检索调试" description="检查候选片段及融合、向量、关键词和重排分数。" />
      <form onSubmit={handleSubmit} className="flex flex-col gap-3 rounded-lg border border-slate-200 bg-white p-4 lg:flex-row lg:items-end">
        <div className="w-full lg:w-56"><Select label="目标知识库" value={kbId} onChange={(event) => handleKbChange(event.target.value)}><option value="">选择知识库</option>{kbs.map((kb) => <option key={kb.id} value={kb.id}>{kb.name}</option>)}</Select></div>
        <div className="min-w-0 flex-1"><Input label="检索问题" value={query} onChange={(event) => handleQueryChange(event.target.value)} placeholder="输入检索测试问题" required /></div>
        <div className="w-24"><Input label="Top-K" value={topK} onChange={(event) => setTopK(event.target.value)} type="number" min={1} max={30} required /></div>
        <Button type="submit" loading={loading} disabled={!kbId || !query.trim()}>运行检索</Button>
      </form>

      {error ? <Alert variant="error">{error}</Alert> : null}

      {loading && results.length === 0 ? <ListSkeleton /> : results.length === 0 ? (
        <EmptyState title="暂无检索结果" description={loading ? "正在运行检索。" : "选择知识库并运行检索后，候选片段会显示在这里。"} iconType="search" />
      ) : (
        <section className="grid min-h-[32rem] overflow-hidden rounded-lg border border-slate-200 bg-white lg:grid-cols-[minmax(17rem,.8fr)_minmax(0,1.2fr)]">
          <div className="min-w-0 border-b border-slate-200 lg:border-b-0 lg:border-r">
            <div className="grid grid-cols-[minmax(0,1fr)_58px] gap-3 border-b border-slate-200 bg-slate-50 px-4 py-3 text-xs font-medium text-slate-600"><span>候选片段</span><span className="text-right">融合</span></div>
            <div className="divide-y divide-slate-200">
              {results.map((item, index) => {
                const active = selected?.chunk_id === item.chunk_id;
                return <button key={item.chunk_id} type="button" onClick={() => selectCandidate(item.chunk_id)} className={"grid w-full grid-cols-[minmax(0,1fr)_58px] gap-3 px-4 py-3 text-left transition-colors focus-visible:-outline-offset-2 " + (active ? "bg-brand-50" : "hover:bg-slate-50")}>
                  <span className="min-w-0"><span className="block truncate text-sm font-medium text-slate-950">{index + 1}. {item.heading_path || "无标题层级"}</span><span className="mt-1 block truncate text-xs text-slate-600">Chunk {item.seq}{item.page_from ? "，第 " + item.page_from + " 页" : ""}{item.neighbor_of ? "，同章节邻段（非检索命中）" : ""}</span></span>
                  <span className={"text-right font-mono text-xs " + (active ? "text-brand-700" : "text-slate-700")}>{formatScore(item.fusion_score)}</span>
                </button>;
              })}
            </div>
          </div>
          <aside className="hidden min-w-0 lg:block">{selected ? <CandidateDetail item={selected} /> : null}</aside>
        </section>
      )}

      <Drawer open={mobileDetailOpen} title="候选片段" onClose={() => setMobileDetailOpen(false)} className="max-w-[42rem]">
        {selected ? <CandidateDetail item={selected} /> : null}
      </Drawer>
    </main>
  );
}
