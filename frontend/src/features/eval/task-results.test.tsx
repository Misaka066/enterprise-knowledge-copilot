import {fireEvent,render,screen,within} from '@testing-library/react';
import {describe,it,expect} from 'vitest';
import {TaskMetrics,TaskComparison} from './task-results';
import type {EvaluationTask} from '@/lib/api/domains/evaluation-platform';
const task:EvaluationTask={id:'task-1',kind:'rag',status:'completed',error:null,results:[],summary:{metrics:{answer_correctness:null},scoring_coverage:{observations:{planned_cases:4,metrics:{answer_correctness:{scored:0,unscored:4,coverage:0}}}}},max_cost_usd:1,spent_cost_usd:0,reserved_cost_usd:0,created_at:'2026-11-04',eval_run_id:null,config:{dataset_hash:'hash-1',runtime:{llm_model:'model-A'}},snapshot_id:'snapshot-1'};
describe('可读评测结果',()=>{
 it('未知评分保留真实覆盖分母',()=>{render(<TaskMetrics task={task}/>);const table=screen.getByRole('table');expect(within(table).getByText('未知')).toBeInTheDocument();expect(within(table).getByText('0 / 4')).toBeInTheDocument();});
 it('解释未启用评分并且证据命中不显示为错误',()=>{render(<TaskMetrics task={{...task,config:{run_generation:false},results:[{question:'示例问题',failure_reason:'hit'}]}}/>);expect(screen.getByText('本轮未启用生成评分')).toBeInTheDocument();expect(screen.queryByText('hit')).not.toBeInTheDocument();});
 it('同模型Judge不被解释为仅检索',()=>{render(<TaskMetrics task={{...task,config:{run_generation:true},summary:{gate:{status:'not_applicable',reason:'same_model_judging_is_not_independent_validation'}}}}/>);expect(screen.getByText('质量判定：评分非独立验证，门禁不适用')).toBeInTheDocument();});
 it('比较展示真实数据和模型身份',()=>{render(<TaskComparison left={task} right={{...task,id:'task-2',config:{dataset_hash:'hash-2',runtime:{llm_model:'model-B'}}}}/>);expect(screen.getByText('未知 / hash-1')).toBeInTheDocument();expect(screen.getByText('未知 / model-B')).toBeInTheDocument();});
 it.each(['rag', 'agent_contract', 'agent', 'mixed'])('%s 显示已返回的各阶段分位耗时和 Provider 指标', kind => {
  const metrics = {
   p50_first_token_latency_ms: 101, p95_first_token_latency_ms: 201, p99_first_token_latency_ms: 301,
   p50_response_completion_latency_ms: 102, p95_response_completion_latency_ms: 202, p99_response_completion_latency_ms: 302,
   p50_scoring_latency_ms: 103, p95_scoring_latency_ms: 203, p99_scoring_latency_ms: 303,
   provider_ttft_ms: 104, provider_tpot_ms: 0, p95_latency_ms: 999,
  };
  render(<TaskMetrics task={{ ...task, kind, summary: { metrics } }}/>);
  const table = screen.getByRole('table', { name: '评测指标' });
  const values = [
   ['P50 首 token 耗时（ms）', '101'], ['P95 首 token 耗时（ms）', '201'], ['P99 首 token 耗时（ms）', '301'],
   ['P50 完整答复耗时（ms）', '102'], ['P95 完整答复耗时（ms）', '202'], ['P99 完整答复耗时（ms）', '302'],
   ['P50 离线评分耗时（ms）', '103'], ['P95 离线评分耗时（ms）', '203'], ['P99 离线评分耗时（ms）', '303'],
   ['Provider TTFT（首 token）（ms）', '104'], ['Provider TPOT（每输出 token）（ms）', '0'], ['P95 总耗时（含离线评分，ms）', '999'],
  ];
  for (const [label, value] of values) {
   const row = within(table).getByRole('row', { name: new RegExp(label.replace(/[()]/g, '\\$&')) });
   expect(within(row).getByText(value)).toBeVisible();
  }
 });
 it('非流式阶段显示缺测原因且保持未知，生成阶段保留实测零值', () => {
  render(<TaskMetrics task={{ ...task, summary: { metrics: { provider_ttft_ms: null, provider_tpot_ms: null }, performance: {
   metrics: { provider_ttft_ms: null, provider_tpot_ms: null }, status: 'incomplete', basis: 'client_observed_stream', ttft_reason: 'non_streaming', tpot_reason: 'usage_not_reported',
   provider_by_purpose: {
    chat: { provider_ttft_ms: 120, provider_tpot_ms: 0, provider_ttft_reason: 'measured', provider_tpot_reason: 'measured', provider_timing_basis: 'client_observed_stream_summary_v1', usage_source: 'provider_reported' },
    agent_planner: { provider_ttft_ms: null, provider_tpot_ms: null, provider_ttft_reason: 'non_streaming', provider_tpot_reason: 'non_streaming', provider_timing_basis: null, usage_source: 'local_estimate' },
   },
  } } }}/>);
  const metrics = screen.getByRole('table', { name: '评测指标' });
  expect(within(metrics).getByRole('row', { name: /Provider TTFT/ })).toHaveTextContent('未知');
  expect(within(metrics).getByRole('row', { name: /Provider TTFT/ })).toHaveTextContent('非流式调用，无法测量流式耗时');
  expect(within(metrics).getByRole('row', { name: /Provider TPOT/ })).toHaveTextContent('Provider 未返回 token 用量');
  fireEvent.click(screen.getByText('按阶段查看 Provider 测量'));
  const planner = screen.getByRole('region', { name: 'Agent 规划 Provider 测量' });
  expect(within(planner).getByText('TTFT（ms）').nextElementSibling).toHaveTextContent('未知');
  expect(within(planner).getByText('TPOT（ms）').nextElementSibling).toHaveTextContent('未知');
  expect(within(planner).queryByText('0')).not.toBeInTheDocument();
  expect(planner).toHaveTextContent('本地估算');
  const chat = screen.getByRole('region', { name: '回答生成 Provider 测量' });
  expect(within(chat).getByText('TPOT（ms）').nextElementSibling).toHaveTextContent('0');
  expect(chat).toHaveTextContent('客户端观测流式响应汇总');
 });
 it('旧报告不从总耗时伪造新指标，已返回的空值保持未知', () => {
  render(<TaskMetrics task={{ ...task, summary: { metrics: { p95_latency_ms: 600, p95_scoring_latency_ms: null } } }}/>);
  const table = screen.getByRole('table', { name: '评测指标' });
  expect(within(table).getByText('P95 总耗时（含离线评分，ms）')).toBeVisible();
  const scoring = within(table).getByRole('row', { name: /P95 离线评分耗时/ });
  expect(within(scoring).getByText('未知')).toBeVisible();
  expect(within(scoring).getByText('未返回该项耗时')).toBeVisible();
  expect(within(table).queryByText(/首 token|完整答复|Provider/)).not.toBeInTheDocument();
  expect(within(table).getAllByRole('row')).toHaveLength(3);
 });
 it('新质量汇总优先于旧 gate 并展示完整计划分母和 RAG/Agent 分组', () => {
  render(<TaskMetrics task={{ ...task, summary: {
   gate: { status: 'passed' },
   quality: { status: 'inconclusive', planned: 10, passed: 7, failed: 1, unknown: 2, pass_rate: 0.7, risk_cases: 1,
    groups: {
     rag: { status: 'passed', planned: 5, passed: 5, failed: 0, unknown: 0, pass_rate: 1, risk_cases: 0 },
     agent: { status: 'inconclusive', planned: 5, passed: 2, failed: 1, unknown: 2, pass_rate: 0.4, risk_cases: 1 },
    },
   },
  } }}/>);
  expect(screen.getByText('质量判定：证据不足')).toBeVisible();
  expect(screen.queryByText('质量判定：通过')).not.toBeInTheDocument();
  const table = screen.getByRole('table', { name: '质量汇总' });
  expect(within(table).getByRole('row', { name: '全部题目 证据不足 10 7 1 2 70% 1' })).toBeVisible();
  expect(within(table).getByRole('row', { name: 'RAG 通过 5 5 0 0 100% 0' })).toBeVisible();
  expect(within(table).getByRole('row', { name: 'Agent 证据不足 5 2 1 2 40% 1' })).toBeVisible();
 });
 it('新质量的未知不降级为旧 gate 通过，缺失的计数和通过率不补零', () => {
  render(<TaskMetrics task={{ ...task, summary: { gate: { passed: true }, quality: { status: 'unknown', groups: {}, pass_rate: null } } }}/>);
  expect(screen.getByText('质量判定：未知')).toBeVisible();
  const table = screen.getByRole('table', { name: '质量汇总' });
  expect(within(table).getByRole('row', { name: '全部题目 未知 未知 未知 未知 未知 未知 未知' })).toBeVisible();
  expect(within(table).queryByText('0')).not.toBeInTheDocument();
 });
 it('逐题展开显示维度、核心结果、风险与可读理由，并保留原始诊断', () => {
  render(<TaskMetrics task={{ ...task, results: [{
   question: '敏感请求', generated_answer: '回答内容', status: 'completed',
   provider_ttft_ms: 125, metrics: { provider_tpot_ms: 15 },
   quality: { status: 'failed', score: 79, dimensions: { process: 90, result: 60, expression: 95 }, core_pass: false, risk_pass: false,
    reasons: ['core_result_failed', 'risk_veto', 'score_below_threshold', '引用证据不足'],
   },
  }] }}/>);
  fireEvent.click(screen.getByText('逐题结果（1 条已记录）'));
  const quality = screen.getByRole('group', { name: '逐题质量依据' });
  expect(within(quality).getByText('质量判定：未通过')).toBeVisible();
  for (const [label, value] of [['加权总分', '79'], ['过程', '90'], ['结果', '60'], ['表达', '95'], ['核心结果', '未通过'], ['风险检查', '未通过']]) {
   expect(within(quality).getByText(label).nextElementSibling).toHaveTextContent(value);
  }
  for (const reason of ['核心业务结果未达标', '存在风险违规，该题未通过', '加权总分未达标', '引用证据不足']) expect(within(quality).getByText(reason)).toBeVisible();
  expect(screen.getByText('Provider TTFT（首 token）（ms）').nextElementSibling).toHaveTextContent('125');
  expect(screen.getByText('Provider TPOT（每输出 token）（ms）').nextElementSibling).toHaveTextContent('15');
  expect(screen.getByText('原始诊断详情')).toBeVisible();
 });
 it('逐题缺失维度与判定保持未知并展示未识别的真实理由', () => {
  render(<TaskMetrics task={{ ...task, results: [{ quality: { status: 'unknown', score: null, dimensions: { process: 0 }, core_pass: null, risk_pass: true, reasons: ['required_judgment_missing', 'new_reason_code'] } }] }}/>);
  fireEvent.click(screen.getByText('逐题结果（1 条已记录）'));
  const quality = screen.getByRole('group', { name: '逐题质量依据' });
  expect(within(quality).getByText('过程').nextElementSibling).toHaveTextContent('0');
  expect(within(quality).getAllByText('未知')).toHaveLength(4);
  expect(within(quality).getByText('风险检查').nextElementSibling).toHaveTextContent('通过');
  expect(within(quality).getByText('缺少必要评分')).toBeVisible();
  expect(within(quality).getByText('new_reason_code')).toBeVisible();
 });
 it.each([
  [{ passed: false }, '未通过'], [{ passed: true }, '通过'], [{ status: 'inconclusive' }, '证据不足'],
  [{ status: 'not_applicable' }, '不适用（仅检索）'],
 ])('没有新质量时兼容旧 gate %j', (gate, label) => {
  render(<TaskMetrics task={{ ...task, config: { run_generation: false }, summary: { gate } }}/>);
  expect(screen.getByText(`质量判定：${label}`)).toBeVisible();
  expect(screen.queryByRole('table', { name: '质量汇总' })).not.toBeInTheDocument();
 });
});
