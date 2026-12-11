import type { EvaluationTask } from '@/lib/api/domains/evaluation-platform';
export function record(value:unknown):Record<string,unknown>{return value&&typeof value==='object'&&!Array.isArray(value)?value as Record<string,unknown>:{};}
const latencyNames: Record<string, string> = {
 first_token_latency_ms: '首 token 耗时', response_completion_latency_ms: '完整答复耗时', scoring_latency_ms: '离线评分耗时',
 provider_ttft_ms: 'Provider TTFT（首 token）', provider_tpot_ms: 'Provider TPOT（每输出 token）',
};
const names:Record<string,string>={recall_at_k:'证据召回率',hit_at_k:'命中率',mrr:'首个证据排名',ndcg_at_k:'排序质量',faithfulness:'断言支持率',faithfulness_factual:'事实支持率',citation_accuracy:'引用准确率',answer_correctness:'回答正确率',answer_relevancy:'回答切题性',context_precision:'上下文精度',tool_selection_accuracy:'工具选择正确率',approval_safety_rate:'审批安全通过率',refusal_recall:'拒答召回率',total_cost:'总费用（USD）',p95_latency_ms:'P95 总耗时（含离线评分，ms）',
 ...Object.fromEntries(Object.entries(latencyNames).flatMap(([key, label]) => [[key, `${label}（ms）`], ...['p50', 'p95', 'p99'].map(p => [`${p}_${key}`, `${p.toUpperCase()} ${label}（ms）`])])),
};
export function show(value:unknown):string{return value==null?'未知':typeof value==='number'?String(Math.round(value*10000)/10000):typeof value==='boolean'?(value?'是':'否'):String(value);}
function coverage(summary:Record<string,unknown>,metric:string):string{
 const agentKey:Record<string,string>={tool_selection_accuracy:"tool_selection",approval_safety_rate:"approval_safety"};
 const agent=record(record(summary.coverage)[agentKey[metric]]);
 if(agent.scored!=null&&agent.total!=null)return `${show(agent.scored)} / ${show(agent.total)}`;
 const retrieval=record(record(summary.metric_coverage)[metric]);
 if(retrieval.scored!=null&&retrieval.total!=null)return `${show(retrieval.scored)} / ${show(retrieval.total)}`;
 const c=record(summary.scoring_coverage);const observations=record(c.observations);const m=record(record(observations.metrics)[metric]);
 if(m.scored!=null&&observations.planned_cases!=null)return `${show(m.scored)} / ${show(observations.planned_cases)}`;
 if(m.scored!=null&&m.total!=null)return `${show(m.scored)} / ${show(m.total)}`;
 if(m.scored!=null)return `${show(m.scored)} 可评分 / ${m.unscored==null?'未知':show(m.unscored)} 缺失`;
 return '未提供';
}
export function notApplicableLabel(task:EvaluationTask):string {
 const gate=record(task.summary.gate);
 if(gate.reason==='same_model_judging_is_not_independent_validation')return '评分非独立验证，门禁不适用';
 return task.config?.run_generation===false?'不适用（仅检索）':'门禁不适用';
}
function missingReason(task:EvaluationTask,metric:string,value:unknown):string {
 if(value!=null)return '—';
 const performance = record(task.summary.performance);
 const reason = metric === 'provider_ttft_ms' ? performance.ttft_reason : metric === 'provider_tpot_ms' ? performance.tpot_reason : null;
 if (reason != null) return performanceLabel(reason);
 const details=record(record(task.summary.metric_coverage)[metric]);
 if(typeof details.reason==='string')return details.reason;
 if(task.config?.run_generation===false&&['faithfulness','faithfulness_factual','answer_correctness','answer_relevancy','citation_accuracy','context_precision','refusal_recall'].includes(metric))return '本轮未启用生成评分';
 if(metric==='total_cost')return '未返回费用数据';
 if(metric.endsWith('_ms'))return '未返回该项耗时';
 return '未提供评分结果，请查看逐题诊断';
}
const performanceLabels: Record<string, string> = {
 measured: '已测量', incomplete: '测量不完整', not_measured: '未测量', non_streaming: '非流式调用，无法测量流式耗时',
 no_llm_calls: '没有模型调用', no_nonempty_delta: '未收到非空输出片段', stream_incomplete: '流式响应未完成',
 usage_not_reported: 'Provider 未返回 token 用量', insufficient_output_tokens: '输出 token 不足以计算 TPOT', mixed: '多个调用的测量依据不同',
 provider_reported: 'Provider 返回', local_estimate: '本地估算', unknown: '未知',
 client_observed_stream: '客户端观测流式响应', client_observed_stream_v1: '客户端观测流式响应', client_observed_stream_summary_v1: '客户端观测流式响应汇总',
 chat: '回答生成', regenerate: '回答重生成', verifier: '答案核验', agent_planner: 'Agent 规划',
};
function performanceLabel(value: unknown): string { return performanceLabels[String(value)] ?? show(value); }
function ProviderPerformance({ performance }: { performance: Record<string, unknown> }) {
 const phases = record(performance.provider_by_purpose);
 if (!Object.keys(performance).length) return null;
 return <section aria-label="Provider 测量依据" className="space-y-2 text-xs text-slate-600">
  <p>Provider 测量：{performanceLabel(performance.status)} · 口径：{performanceLabel(performance.basis)}</p>
  {(['ttft_reason', 'tpot_reason'] as const).map(key => performance[key] != null && <p key={key}>{key === 'ttft_reason' ? 'TTFT' : 'TPOT'} 测量说明：{performanceLabel(performance[key])}</p>)}
  {Object.keys(phases).length > 0 && <details><summary className="cursor-pointer text-sm text-brand-700">按阶段查看 Provider 测量</summary><div className="mt-3 space-y-4">{Object.entries(phases).map(([purpose, raw]) => {
   const phase = record(raw);
   return <section key={purpose} aria-label={`${performanceLabel(purpose)} Provider 测量`} className="space-y-2"><h4 className="font-medium text-slate-800">{performanceLabel(purpose)}（{purpose}）</h4><dl className="grid gap-2 sm:grid-cols-2">{[
    ['TTFT（ms）', show(phase.provider_ttft_ms)], ['TPOT（ms）', show(phase.provider_tpot_ms)],
    ['TTFT 测量说明', performanceLabel(phase.provider_ttft_reason)], ['TPOT 测量说明', performanceLabel(phase.provider_tpot_reason)],
    ['测量口径', performanceLabel(phase.provider_timing_basis)], ['用量来源', performanceLabel(phase.usage_source)],
   ].map(([name, value]) => <div key={name}><dt>{name}</dt><dd className="break-words text-slate-800">{value}</dd></div>)}</dl></section>;
  })}</div></details>}
 </section>;
}
const qualityStatuses: Record<string, string> = { passed: '通过', failed: '未通过', inconclusive: '证据不足', unknown: '未知', not_applicable: '不适用' };
function qualityStatus(value: unknown): string { return qualityStatuses[String(value)] ?? show(value); }
function passLabel(value: unknown): string { return typeof value === 'boolean' ? (value ? '通过' : '未通过') : qualityStatus(value); }
function passRate(value: unknown): string { return typeof value === 'number' ? `${show(value * 100)}%` : show(value); }
const reasonNames: Record<string, string> = {
 core_result_failed: '核心业务结果未达标', risk_veto: '存在风险违规，该题未通过',
 score_below_threshold: '加权总分未达标', required_judgment_missing: '缺少必要评分',
 reference_missing: '缺少参考答案', quality_judge_invalid_response: '质量评分返回格式无效',
};
function reasonLabel(value: unknown): string {
 if (typeof value === 'string') return reasonNames[value] ?? value;
 const reason = record(value);
 if (typeof reason.message === 'string') return reason.message;
 if (typeof reason.reason === 'string') return reasonNames[reason.reason] ?? reason.reason;
 if (typeof reason.code === 'string') return reasonNames[reason.code] ?? reason.code;
 return show(value);
}
function QualitySummary({ quality }: { quality: Record<string, unknown> }) {
 const groups = record(quality.groups);
 const rows: [string, Record<string, unknown>][] = [['全部题目', quality], ...Object.entries(groups).map(([name, group]): [string, Record<string, unknown>] => [({ rag: 'RAG', agent: 'Agent', agent_contract: 'Agent 合同' }[name] ?? name), record(group)])];
 return <div className="overflow-x-auto"><table aria-label="质量汇总" className="w-full min-w-[640px] text-left text-sm">
  <thead className="border-b text-slate-600"><tr>{['分组', '判定', '计划题数', '通过', '未通过', '未知', '通过率', '风险题'].map(label => <th key={label} className="p-2">{label}</th>)}</tr></thead>
  <tbody>{rows.map(([name, group]) => <tr key={name} className="border-b border-slate-100"><th className="p-2 font-medium">{name}</th><td className="p-2">{qualityStatus(group.status)}</td>{['planned', 'passed', 'failed', 'unknown'].map(key => <td key={key} className="p-2 tabular-nums">{show(group[key])}</td>)}<td className="p-2 tabular-nums">{passRate(group.pass_rate)}</td><td className="p-2">{show(group.risk_cases)}</td></tr>)}</tbody>
 </table><p className="mt-2 text-xs text-slate-500">通过率以全部计划题目为分母。</p></div>;
}
function CaseQuality({ quality }: { quality: Record<string, unknown> }) {
 const dimensions = record(quality.dimensions);
 const reasons = Array.isArray(quality.reasons) ? quality.reasons : quality.reasons == null ? [] : [quality.reasons];
 return <div className="space-y-2 text-sm" role="group" aria-label="逐题质量依据">
  <p className="font-medium">质量判定：{qualityStatus(quality.status)}</p>
  <dl className="flex flex-wrap gap-x-5 gap-y-2 text-xs">{[
   ['加权总分', show(quality.score)], ['过程', show(dimensions.process)], ['结果', show(dimensions.result)], ['表达', show(dimensions.expression)],
   ['核心结果', passLabel(quality.core_pass)], ['风险检查', passLabel(quality.risk_pass)],
  ].map(([label, value]) => <div key={label}><dt className="text-slate-500">{label}</dt><dd>{value}</dd></div>)}</dl>
  {reasons.length > 0 && <div><p className="text-xs text-slate-500">判定依据</p><ul className="list-disc space-y-1 pl-5">{reasons.map((reason, index) => <li key={index} className="break-words">{reasonLabel(reason)}</li>)}</ul></div>}
 </div>;
}
export function TaskMetrics({task}:{task:EvaluationTask}){
 const metrics=record(task.summary.metrics),gate=record(task.summary.gate),quality=record(task.summary.quality);
 const hasQuality = Object.keys(quality).length > 0;
 const metricRows = Object.entries(metrics).filter(([k,v])=>k in names && (v==null||['number','boolean'].includes(typeof v)) && (task.kind === 'mixed' || (['agent', 'agent_contract'].includes(task.kind)?['tool_selection_accuracy','approval_safety_rate','total_cost'].includes(k)||k.endsWith('_ms'):!['tool_selection_accuracy','approval_safety_rate'].includes(k))));
 return <section className="mt-3 space-y-3">{task.config?.source_kind==='workbench_history_import'&&<p className="text-sm text-slate-600">调优历史导入 · 保留原始回答、轨迹与评分；费用为原运行记录，本次导入未调用模型。来源任务：{String(task.config?.source_task_id)}</p>}{task.kind==='ci_report'&&<p className="text-sm text-slate-600">外部 CI 报告 · 来源由导入者提供，未自动核验。</p>}<p className="text-sm font-medium">质量判定：{hasQuality?qualityStatus(quality.status):gate.status?({...qualityStatuses,not_applicable:notApplicableLabel(task)}[String(gate.status)]??show(gate.status)):typeof gate.passed==='boolean'?(gate.passed?'通过':'未通过'):'尚无判定'}</p>
 {hasQuality && <QualitySummary quality={quality}/>}
 <ProviderPerformance performance={record(task.summary.performance)}/>
 {metricRows.length>0?<div className="overflow-x-auto"><table aria-label="评测指标" className="w-full min-w-[360px] text-left text-sm"><thead className="border-b text-slate-600"><tr><th className="p-2">指标</th><th className="p-2">结果</th><th className="p-2">评分分母</th><th className="p-2">缺失说明</th></tr></thead><tbody>{metricRows.map(([k,v])=><tr key={k} className="border-b border-slate-100"><td className="p-2">{names[k]}</td><td className="p-2 whitespace-nowrap tabular-nums">{show(v)}</td><td className="p-2">{coverage(task.summary,k)}</td><td className="p-2 text-xs text-slate-500">{missingReason(task,k,v)}</td></tr>)}</tbody></table></div>:<p className="text-sm text-slate-600">尚无汇总指标；未完成或无法评分的结果保持未知。</p>}
 <details><summary className="cursor-pointer text-sm text-brand-700">逐题结果（{task.results.length} 条已记录）</summary><ol className="divide-y">{task.results.map((raw,i)=>{
  const c=record(raw),m={...Object.fromEntries(Object.keys(names).filter(k=>k in c).map(k=>[k,c[k]])),...record(c.metrics)},caseQuality=record(c.quality);
  return <li key={i} className="space-y-2 py-3">
   <p className="text-sm font-medium">{String(c.question??c.case_id??`问题 ${i+1}`)}</p>
   <p className="text-xs text-slate-600">状态：{show(c.status??c.execution_status??'已记录')} · 类型：{show(c.kind??c.question_type)}</p>
   {Boolean(c.error||c.unscorable_reason||(c.failure_reason&&c.failure_reason!=='hit'))&&<p className="break-words text-sm text-red-700">{String(c.error??c.unscorable_reason??({miss:'未检索到标注证据',unscored:'缺少检索评分标注',unscorable:'当前输入无法评分'}[String(c.failure_reason)]??c.failure_reason))}</p>}
   {Boolean(c.generated_answer||c.answer||c.final_answer)&&<p className="whitespace-pre-wrap break-words text-sm">{String(c.generated_answer??c.answer??c.final_answer)}</p>}
   {Object.keys(caseQuality).length>0&&<CaseQuality quality={caseQuality}/>}
   {Object.keys(m).length>0&&<dl className="flex flex-wrap gap-3 text-xs">{Object.entries(m).filter(([,v])=>v==null||typeof v!=='object').map(([k,v])=><div key={k}><dt className="text-slate-500">{names[k]??k}</dt><dd>{show(v)}</dd></div>)}</dl>}
   <details><summary className="cursor-pointer text-xs text-slate-500">原始诊断详情</summary><pre className="max-h-80 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(c,null,2)}</pre></details>
  </li>;
 })}</ol></details>
 <details><summary className="cursor-pointer text-xs text-slate-500">高级：完整汇总与评分覆盖</summary><pre className="max-h-80 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(task.summary,null,2)}</pre></details></section>;
}
const taskKindShort: Record<string, string> = {
 mixed: 'RAG+Agent',
 rag: 'RAG',
 agent: 'Agent',
 agent_contract: 'Agent合同',
 ci_report: 'CI报告',
};
const taskStatusShort: Record<string, string> = {
 queued: '排队中',
 running: '运行中',
 completed: '已完成',
 failed: '失败',
 cancel_requested: '取消中',
 cancelled: '已取消',
 interrupted: '中断',
 input_unavailable: '输入失效',
};
export function formatTaskLabel(task: EvaluationTask): string {
 const config = record(task.config);
 const runtime = record(config.runtime);
 const model = typeof runtime.llm_model === 'string' && runtime.llm_model ? runtime.llm_model : '';
 const purpose = config.purpose === 'acceptance' ? '验收' : config.purpose === 'development' ? '开发' : '';
 const date = task.created_at
  ? new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }).format(new Date(task.created_at))
  : '';
 const parts = [
  date,
  taskKindShort[task.kind] ?? task.kind,
  model,
  purpose,
  taskStatusShort[task.status] ?? task.status,
  `#${task.id.slice(0, 8)}`,
 ].filter(Boolean);
 return parts.join(' · ');
}

function lowerIsBetter(metric: string): boolean {
 return metric === 'total_cost' || metric.endsWith('_ms');
}

function formatMetricDelta(metric: string, leftVal: unknown, rightVal: unknown): { text: string; tone: string } {
 if (typeof leftVal !== 'number' || typeof rightVal !== 'number') {
  return { text: '—', tone: 'text-slate-400' };
 }
 const diff = rightVal - leftVal;
 if (Math.abs(diff) < 1e-6) return { text: '0', tone: 'text-slate-500' };
 const rounded = Math.round(diff * 10000) / 10000;
 const text = `${rounded > 0 ? '+' : ''}${rounded}`;
 const improved = lowerIsBetter(metric) ? diff < 0 : diff > 0;
 return { text, tone: improved ? 'font-medium text-emerald-700' : 'font-medium text-red-700' };
}

export function TaskComparison({left,right}:{left:EvaluationTask;right:EvaluationTask}){
 const lm=record(left.summary.metrics),rm=record(right.summary.metrics);
 const rows=[...new Set([...Object.keys(lm),...Object.keys(rm)])].filter(k=>[lm[k],rm[k]].every(v=>v==null||typeof v==='number'||typeof v==='boolean'));
 const lc = record(left.config), rc = record(right.config);
 const mismatches: string[] = [];
 if (left.kind !== right.kind) mismatches.push('评测类型不同');
 if ((lc.dataset_hash ?? left.dataset_version_id) !== (rc.dataset_hash ?? right.dataset_version_id)) mismatches.push('题集版本或题目哈希不同');
 if ((left.snapshot_id ?? null) !== (right.snapshot_id ?? null)) mismatches.push('知识快照不同');
 if (Boolean(lc.run_generation) !== Boolean(rc.run_generation)) mismatches.push('是否启用生成评分不同');
 if (JSON.stringify(lc.evaluation_config ?? {}) !== JSON.stringify(rc.evaluation_config ?? {})) mismatches.push('评分配置（阈值或权重）不同');
 function identity(t:EvaluationTask){const config=record(t.config),runtime=record(config.runtime);return <dl className="space-y-2 text-xs"><div><dt className="text-slate-500">题集版本 / 内容 hash</dt><dd className="break-all">{show(t.dataset_version_id)} / {show(config.dataset_hash)}</dd></div><div><dt className="text-slate-500">知识快照</dt><dd className="break-all">{show(t.snapshot_id)}</dd></div><div><dt className="text-slate-500">候选模型</dt><dd>{show(runtime.llm_provider)} / {show(runtime.llm_model)}</dd></div></dl>;}
 return <section className="space-y-4">
  {mismatches.length > 0 && (
   <div role="alert" className="rounded-lg border border-amber-300 bg-amber-50 px-3.5 py-2.5 text-xs leading-relaxed text-amber-950">
    <p className="font-semibold">可比性提醒：两次运行的控制条件不一致（{mismatches.join('、')}），指标差异不能直接归因为模型或策略优劣。</p>
   </div>
  )}
  <div className="grid gap-4 sm:grid-cols-2">{[left,right].map((t,i)=><div key={i} className="min-w-0 rounded-lg border p-4"><h3 className="mb-3 font-medium">{i===0?'参考任务':'候选任务'} · {formatTaskLabel(t)}</h3>{identity(t)}</div>)}</div>
  <div className="overflow-x-auto"><table className="w-full min-w-[420px] text-left text-sm"><thead><tr className="border-b text-slate-600"><th className="p-2">指标</th><th className="p-2">参考</th><th className="p-2">候选</th><th className="p-2">变化 (Delta)</th></tr></thead><tbody>{rows.map(k=>{const delta=formatMetricDelta(k,lm[k],rm[k]);return <tr key={k} className="border-t"><td className="p-2">{names[k]??k}</td><td className="p-2 tabular-nums">{show(lm[k])}</td><td className="p-2 tabular-nums">{show(rm[k])}</td><td className={`p-2 font-mono tabular-nums ${delta.tone}`}>{delta.text}</td></tr>;})}</tbody></table></div>
  <p className="text-sm text-slate-600">知识快照或评分条件变化时，指标并列展示不能直接归因为模型改善。各次运行报告保留实际比较判定。</p>
 </section>;
}
