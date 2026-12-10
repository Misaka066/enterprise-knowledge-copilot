"use client";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { useAppSession } from "@/components/app-session-provider";
import { PageHeader } from "@/components/ui/page-header";
import { SectionTabs } from "@/components/ui/section-tabs";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/input";
import { EmptyState } from "@/components/ui/empty-state";
import { StatusBadge } from "@/components/ui/status-badge";
import { ListSkeleton } from "@/components/ui/skeleton";
import { listKnowledgeBases } from "@/lib/api/domains/knowledge-bases";
import { cancelJob, reindexDocument } from "@/lib/api/domains/documents";
import { createSnapshot, listAssets, listDataJobs, listSnapshots, type DataAsset, type DataJob, type KnowledgeSnapshot } from "@/lib/api/domains/data-platform";
import { statusLabel, publishStatusLabel } from "@/lib/status-labels";
import type { KnowledgeBase } from "@/lib/api/types";
const PAGE_SIZE=30;
const tabs=[{id:"assets",label:"知识资产"},{id:"governance",label:"治理待办"},{id:"jobs",label:"摄入任务"},{id:"snapshots",label:"知识快照"}];
const quality:Record<string,string>={passed:"质量通过",degraded:"质量降级",failed:"质量未通过",unassessed:"尚未评估",pending:"等待评估"};
const reasons:Record<string,string>={"quality_status:degraded":"质量降级，待复核","quality_status:failed":"质量检查未通过","review_status:pending":"等待人工复核","publish_status:pending":"等待验收发布","index_status:failed":"索引失败",duplicate:"重复文档",ingestion_failed:"摄入失败",possible_conflict:"可能存在制度冲突"};
export default function DataPage(){
 const session=useAppSession(),{token,currentWorkspaceId}=session;
 const [kbs,setKbs]=useState<KnowledgeBase[]>([]),[kb,setKb]=useState(""),[input,setInput]=useState(""),[query,setQuery]=useState(""),[tab,setTab]=useState("assets"),[page,setPage]=useState(0);
 const [assets,setAssets]=useState<DataAsset[]>([]),[jobs,setJobs]=useState<DataJob[]>([]),[snapshots,setSnapshots]=useState<KnowledgeSnapshot[]>([]);
 const [assetFacet,setAssetFacet]=useState<"all"|"feedback"|"eval"|"candidate">("all");
 const [name,setName]=useState(""),[error,setError]=useState(""),[loading,setLoading]=useState(true),[busy,setBusy]=useState(false),[revision,setRevision]=useState(0);
 const generation=useRef(0),scope=`${currentWorkspaceId}:${kb}:${query}:${tab}:${page}`,scopeRef=useRef(scope);scopeRef.current=scope;
 const isAdmin=session.user?.role==="admin",canSnapshot=isAdmin||kbs.find(k=>k.id===kb)?.current_user_permission==="owner";
 const permission=(id:string)=>kbs.find(k=>k.id===id)?.current_user_permission;
 const canWrite=(id:string)=>isAdmin||["write","owner"].includes(permission(id)??"");
 const canOwn=(id:string)=>isAdmin||permission(id)==="owner";
 useEffect(()=>{const timer=setTimeout(()=>{setQuery(input.trim());setPage(0);},300);return()=>clearTimeout(timer);},[input]);
 useEffect(()=>{
  setKb("");setPage(0);setKbs([]);setAssets([]);setJobs([]);setSnapshots([]);
  if(!token||!currentWorkspaceId||session.user?.is_demo)return;
  const c=new AbortController();
  listKnowledgeBases(token,{workspaceId:currentWorkspaceId},c.signal).then(rows=>{if(!c.signal.aborted)setKbs(rows);}).catch(e=>{if(!c.signal.aborted)setError(e instanceof Error?e.message:"知识库加载失败");});
  return()=>c.abort();
 },[token,currentWorkspaceId,session.user?.is_demo]);
 useEffect(()=>{
  const request=++generation.current,c=new AbortController();setLoading(true);setError("");setAssets([]);setJobs([]);setSnapshots([]);
  if(!token||!currentWorkspaceId||session.user?.is_demo||(tab==="snapshots"&&(!kb||!canSnapshot))){setLoading(false);return()=>c.abort();}
  const params=new URLSearchParams({workspace_id:currentWorkspaceId,limit:String(PAGE_SIZE),offset:String(page*PAGE_SIZE)});
  if(kb)params.set("knowledge_base_id",kb);if(query)params.set("q",query);if(tab==="governance")params.set("governance_only","true");
  async function load(){try{
   if(tab==="snapshots"){const rows=await listSnapshots(token!,kb,c.signal);if(!c.signal.aborted&&request===generation.current)setSnapshots(rows);}
   else if(tab==="jobs"){const rows=await listDataJobs(token!,params.toString(),c.signal);if(!c.signal.aborted&&request===generation.current)setJobs(rows);}
   else{const rows=await listAssets(token!,params.toString(),c.signal);if(!c.signal.aborted&&request===generation.current)setAssets(rows);}
  }catch(e){if(!c.signal.aborted&&request===generation.current)setError(e instanceof Error?e.message:"加载失败，请重试。");}
  finally{if(!c.signal.aborted&&request===generation.current)setLoading(false);}}
  void load();return()=>c.abort();
 },[token,currentWorkspaceId,kb,query,tab,page,revision,canSnapshot,session.user?.is_demo]);
 useEffect(()=>{if(tab!=="jobs"||!jobs.some(j=>["pending","running","cancel_requested"].includes(j.status)))return;const timer=setInterval(()=>setRevision(v=>v+1),5000);return()=>clearInterval(timer);},[tab,jobs]);
 async function action(fn:()=>Promise<unknown>){const origin=scopeRef.current;setBusy(true);setError("");try{await fn();if(origin===scopeRef.current)setRevision(v=>v+1);}catch(e){if(origin===scopeRef.current)setError(e instanceof Error?e.message:"操作失败，请重试。");}finally{setBusy(false);}}
 const visibleAssets=assets.filter(a=>{
  if(assetFacet==="feedback")return a.feedback_count>0;
  if(assetFacet==="eval")return a.eval_case_count>0;
  if(assetFacet==="candidate")return a.candidate_version_no!=null||a.governance_reasons.length>0;
  return true;
 });
 const count=tab==="jobs"?jobs.length:assets.length;
 if(session.user?.is_demo)return <main className="app-page"><PageHeader title="数据中台"/><Alert>演示会话不开放数据管理。</Alert></main>;
 return <main className="app-page space-y-5">
  <PageHeader title="数据中台" description="维护知识资产与发布质量，为评测固定可追溯的知识版本。" actions={<Button variant="secondary" disabled={loading} onClick={()=>setRevision(v=>v+1)}>刷新</Button>}/>
  <div className="flex flex-wrap items-end justify-between gap-3 rounded-lg border border-slate-200 bg-white p-4">
   <div className="flex flex-1 flex-wrap items-end gap-3">
    <Select label="知识库" containerClassName="w-full sm:w-72" value={kb} onChange={e=>{setKb(e.target.value);setPage(0);setName("");}}><option value="">当前工作区全部知识库</option>{kbs.map(k=><option key={k.id} value={k.id}>{k.name}</option>)}</Select>
    {['assets','governance'].includes(tab)&&<Input label="搜索文档" type="search" containerClassName="w-full sm:w-64" value={input} onChange={e=>setInput(e.target.value)} placeholder="按文件名搜索"/>}
   </div>
   {['assets','governance'].includes(tab)&&<div className="flex flex-wrap items-center gap-1.5 text-xs" role="group" aria-label="资产快捷筛选">
    {([["all","全部"],["feedback","有反馈"],["eval","有评测样本"],["candidate","待处理"]] as const).map(([id,label])=><button key={id} type="button" onClick={()=>setAssetFacet(id)} className={`min-h-8 rounded-lg border px-2.5 font-medium transition-colors ${assetFacet===id?"border-brand-600 bg-brand-50 text-brand-700":"border-slate-200 bg-white text-slate-600 hover:bg-slate-50"}`}>{label}</button>)}
   </div>}
  </div>
  <SectionTabs items={tabs} value={tab} onChange={v=>{setTab(v);setPage(0);setAssetFacet("all");}} label="数据管理"/>
  {error&&<Alert variant="error">{error}</Alert>}
  {loading?<div role="status" aria-label="正在加载数据"><ListSkeleton/></div>:!error&&<>
   {['assets','governance'].includes(tab)&&(visibleAssets.length===0?<EmptyState title={assetFacet!=='all'?'当前快捷筛选下没有匹配文档':tab==='governance'?'当前没有治理待办':'没有匹配的文档'} description={assetFacet!=='all'?'切换到“全部”查看当前页所有文档资产。':page>0?'本页没有更多记录，请返回上一页。':'调整知识库或搜索条件，或先在知识库中上传文档。'} iconType={assetFacet!=='all'?'search':'database'} action={assetFacet!=='all'?<Button size="sm" variant="secondary" onClick={()=>setAssetFacet('all')}>查看全部</Button>:<Link href="/kb" className="text-sm text-brand-700">前往知识库</Link>}/>:<div className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">{visibleAssets.map(a=><article key={a.id} className="flex min-w-0 flex-col justify-between gap-3 p-4 transition-colors hover:bg-slate-50/70 sm:flex-row sm:items-start sm:p-5"><div className="min-w-0 space-y-2"><Link className="block font-medium text-brand-700 hover:underline [overflow-wrap:anywhere]" href={`/kb/${a.knowledge_base_id}/documents?document=${a.id}`}>{a.filename}</Link><div className="flex flex-wrap items-center gap-2"><span className="min-w-0 text-xs text-slate-500 [overflow-wrap:anywhere]">{a.kb_name} · {a.version_no==null?'尚无服务版本':`现行 v${a.version_no}`}</span><StatusBadge status={a.status}>{statusLabel(a.status)}</StatusBadge>{a.version_no!=null&&<span className="text-xs text-slate-600">{quality[a.quality_status??'']??'尚未评估'} · {publishStatusLabel(a.publish_status??'not_required')}</span>}</div>{a.candidate_version_no!=null&&<p className="text-sm text-amber-800">待处理 v{a.candidate_version_no} · {quality[a.candidate_status?.quality??'']??'尚未评估'} · {publishStatusLabel(a.candidate_status?.publish??'pending')}</p>}<p className="text-xs text-slate-500">关联反馈 {a.feedback_count} · 评测样本 {a.eval_case_count}</p>{a.governance_reasons.length>0&&<p className="text-sm text-amber-800">{a.governance_reasons.map(r=>reasons[r]??'需要人工检查').join('；')}</p>}</div><div className="flex shrink-0 gap-3 text-sm"><Link className="text-brand-700 hover:underline" href={`/kb/${a.knowledge_base_id}/documents?document=${a.id}`}>查看文档</Link><Link className="text-brand-700 hover:underline" href={`/eval?kb=${a.knowledge_base_id}`}>查看评测</Link></div></article>)}</div>)}
   {tab==='jobs'&&(jobs.length===0?<EmptyState title="没有摄入任务" description="上传文档后，解析与索引任务会出现在这里。"/>:<div className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">{jobs.map(j=><article key={j.id} className="flex min-w-0 flex-col justify-between gap-3 p-4 sm:flex-row sm:p-5"><div className="min-w-0 space-y-2"><p className="font-medium [overflow-wrap:anywhere]">{j.filename||j.kb_name}</p><div className="flex min-w-0 flex-wrap items-center gap-2"><StatusBadge status={j.status}>{statusLabel(j.status)}</StatusBadge><span className="min-w-0 text-xs text-slate-500 [overflow-wrap:anywhere]">{j.kb_name} · {j.progress}%</span></div>{j.error&&<p className="max-w-xl text-sm text-red-700 [overflow-wrap:anywhere]">{j.error}</p>}</div><div className="flex items-start gap-2">{canWrite(j.kb_id)&&['pending','running'].includes(j.status)&&<Button size="sm" variant="secondary" disabled={busy} onClick={()=>void action(()=>cancelJob(token!,j.id))}>取消任务</Button>}{canOwn(j.kb_id)&&j.retryable&&j.document_id&&<Button size="sm" variant="secondary" disabled={busy} onClick={()=>void action(()=>reindexDocument(token!,j.document_id!))}>重试索引</Button>}<Link href={`/kb/${j.kb_id}/jobs`} className="px-2 py-2 text-sm text-brand-700 hover:underline">任务详情</Link></div></article>)}</div>)}
   {tab==='snapshots'&&(!kb?<EmptyState title="选择知识库查看快照" description="快照固定一个知识库在业务日的完整文档版本集合。"/>:!canSnapshot?<Alert>只有该知识库的所有者和平台管理员可以创建、查看历史知识快照。您仍可浏览知识资产与摄入记录。</Alert>:<section className="space-y-4"><form className="flex flex-col gap-3 rounded-lg border border-slate-200 bg-white p-4 sm:flex-row sm:items-end sm:p-5" onSubmit={e=>{e.preventDefault();void action(async()=>{await createSnapshot(token!,kb,name.trim());if(scope===scopeRef.current)setName('');});}}><Input label="快照名称" required maxLength={200} value={name} onChange={e=>setName(e.target.value)} helperText="固定当前业务日已发布且有效的文档版本。"/><Button type="submit" loading={busy} disabled={!name.trim()}>创建知识快照</Button></form>{snapshots.length===0?<EmptyState title="尚未创建知识快照" description="创建后可在评测中绑定固定的知识输入。"/>:<div className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">{snapshots.map(s=><article key={s.id} className="flex min-w-0 flex-col justify-between gap-3 p-4 sm:flex-row sm:p-5"><div className="min-w-0 space-y-2"><p className="font-medium [overflow-wrap:anywhere]">{s.name}</p><div className="flex flex-wrap items-center gap-2"><span className="text-xs text-slate-500">{s.business_date} · {s.manifest.versions?.length??0} 个文档版本</span><StatusBadge variant={s.status==='available'?'neutral':'warning'}>{s.status==='available'?'来源完整':'来源不可用'}</StatusBadge></div><details className="text-xs text-slate-500"><summary className="cursor-pointer">版本标识</summary><p className="mt-2 break-all font-mono">{s.content_hash}</p></details></div><Link href={`/eval?kb=${kb}`} className="shrink-0 text-sm text-brand-700 hover:underline">用于评测 →</Link></article>)}</div>}<p className="text-xs text-slate-500">最多显示最近 200 个快照；提交评测时还会校验索引与模型身份。</p></section>)}
   {tab!=='snapshots'&&(page>0||count===PAGE_SIZE)&&<div className="flex items-center justify-between border-t border-slate-200 pt-4"><span className="text-xs text-slate-500">第 {page+1} 页 · 本页 {count} 条</span><div className="flex gap-2"><Button size="sm" variant="secondary" disabled={page===0} onClick={()=>setPage(p=>p-1)}>上一页</Button><Button size="sm" variant="secondary" disabled={count<PAGE_SIZE} onClick={()=>setPage(p=>p+1)}>下一页</Button></div></div>}
  </>}
 </main>;
}
