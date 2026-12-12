import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { apiGet, apiPost, requestJson } from '@/lib/api/transport';
import { getDatasets, getTasks, getVersions, type EvaluationTask } from '@/lib/api/domains/evaluation-platform';
import { listSnapshots } from '@/lib/api/domains/data-platform';
import { WorkbenchPanel } from './workbench-panel';

vi.mock('@/lib/api/transport', () => ({ apiGet: vi.fn(), apiPost: vi.fn(), requestJson: vi.fn() }));
vi.mock('@/lib/api/domains/evaluation-platform', () => ({ getDatasets: vi.fn(), getTasks: vi.fn(), getVersions: vi.fn(), getBudgetDomains: (token: string, kb: string, signal: AbortSignal) => apiGet(`/eval/workbench/budgets?knowledge_base_id=${encodeURIComponent(kb)}`, token, signal) }));
vi.mock('@/lib/api/domains/data-platform', () => ({ listSnapshots: vi.fn() }));

const base = '/eval/workbench';
const samplingPath = `${base}/sampling?knowledge_base_id=kb-1`;
const defaultPolicy = { knowledge_base_id: 'kb-1', enabled: false, dataset_id: null, target_size: 100 };
const budget = { id: 'budget-1', name: '共享累计预算', cap_usd: 100, acceptance_reserve_usd: 30, spent_usd: 12.5, reserved_usd: 3 };
const prompts = [
  { id: 'prompt-generation', name: '生成策略一', module: 'generation', content: '根据证据回答' },
  { id: 'prompt-verification', name: '核验策略一', module: 'verification', content: '逐条核验' },
];
const datasets = [
  { id: 'dataset-1', name: 'RAG 开发集', kind: 'rag' as const, knowledge_base_id: 'kb-1', draft_cases: [], evaluation_config: { dataset_role: 'online' as const } },
  { id: 'dataset-2', name: '另一个题集', kind: 'rag' as const, knowledge_base_id: 'kb-1', draft_cases: [], evaluation_config: { dataset_role: 'online' as const } },
];
const version = { id: 'version-1', dataset_id: 'dataset-1', version_no: 1, cases: [], snapshot_id: 'snapshot-1', dataset_hash: 'hash-1', kind: 'rag', evaluation_config: { dataset_role: 'core' as const } };
const task: EvaluationTask = { id: 'task-1', dataset_version_id: 'version-1', snapshot_id: 'snapshot-1', kind: 'rag', status: 'completed', error: null, summary: {}, max_cost_usd: 2.5, spent_cost_usd: 1, reserved_cost_usd: 0, created_at: '2026-11-15', eval_run_id: null, results: [{ case_id: 'case-1', question: '如何恢复服务？', generated_answer: '按流程恢复', quality: { status: 'failed' } }] };
const tasks = [task, { ...task, id: 'task-2', results: [] }];
const sample = { id: 'sample-1', status: 'pending', source_kind: 'feedback', snapshot: { question: '回流问题', answer: '实际回答' }, annotation: { question: '回流问题', expected_answer: '参考答案', custom: { keep: true }, evidence_anchors: ['证据一', '证据二'] } };
const review = { selection: { random_case_ids: ['case-1', 'case-2'], focused_case_ids: ['case-1'] }, reviews: [{ case_id: 'case-old', selection: 'random', reason: '已检查' }], agreement: { random: { agreement_rate: 0.8, total: 5 }, focused: { agreement_rate: null, total: 0 } } };
let responses: Record<string, unknown>;

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('Tests must not make real network requests')));
  responses = {
    [`${base}/budgets?knowledge_base_id=kb-1`]: [budget],
    [`${base}/prompts?knowledge_base_id=kb-1`]: prompts,
    [`${base}/experiments?knowledge_base_id=kb-1`]: [{ id: 'experiment-1', name: '已有实验', status: 'draft' }],
    [`${base}/samples?knowledge_base_id=kb-1`]: [sample],
    [samplingPath]: defaultPolicy,
    [`${base}/issues?knowledge_base_id=kb-1`]: [{ id: 'issue-1', case_id: 'case-1', category: 'engineering', status: 'open', fix: { version: 'old-version', custom: [1, 2] }, regression_task_id: null, note: '原始记录' }],
    [`${base}/tasks/task-1/reviews`]: review,
    [`${base}/tasks/task-2/reviews`]: { selection: { random_case_ids: ['task-2-case'], focused_case_ids: [] }, reviews: [], agreement: null },
    [`${base}/experiments/experiment-1/comparison`]: { comparable: false, reason: '知识快照不同', metrics: { answer_correctness: { A: 0.7, B: 0.8 } } },
  };
  vi.mocked(apiGet).mockImplementation(async path => {
    if (!(path in responses)) throw new Error(`Unexpected GET ${path}`);
    return responses[path] as never;
  });
  vi.mocked(apiPost).mockResolvedValue({ id: 'created' });
  vi.mocked(requestJson).mockResolvedValue({});
  vi.mocked(getDatasets).mockResolvedValue(datasets);
  vi.mocked(getTasks).mockResolvedValue(tasks);
  vi.mocked(getVersions).mockResolvedValue([version]);
  vi.mocked(listSnapshots).mockResolvedValue([{ id: 'snapshot-1', name: '知识快照一', business_date: '2026-11-15' }] as Awaited<ReturnType<typeof listSnapshots>>);
});
afterEach(() => { expect(fetch).not.toHaveBeenCalled(); vi.unstubAllGlobals(); });

function deferred<T>() {
  let resolve!: (value: T) => void, reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}
function fill(label: string, value: string) { fireEvent.change(screen.getByLabelText(label), { target: { value } }); }
function tab(name: string) { fireEvent.click(within(screen.getByRole('navigation', { name: '工作台功能' })).getByRole('button', { name })); }
async function mount() {
  const view = render(<WorkbenchPanel token="test-token" kbId="kb-1"/>);
  await screen.findByRole('button', { name: '查看比较' });
  return view;
}
async function experimentForm() {
  fill('实验名称', '单模块对照');
  fill('实验数据集', 'dataset-1');
  await screen.findByRole('option', { name: '版本 1' });
  fill('实验冻结版本', 'version-1');
  fill('实验累计预算', 'budget-1');
  fill('实验任务预算上限（USD）', '2.5');
}
async function selectReview() {
  tab('人工复核'); fill('复核任务', 'task-1');
  await screen.findByLabelText('复核题目');
  fill('复核题目', 'case-1');
}

describe('工作台实验、预算与 Prompt', () => {
  it('A/B 执行结束时同步当前对比与预算，之后停止轮询', async () => {
    const list = `${base}/experiments?knowledge_base_id=kb-1`;
    const comparison = `${base}/experiments/experiment-1/comparison`;
    const balances = `${base}/budgets?knowledge_base_id=kb-1`;
    const record = { id: 'experiment-1', name: '已有实验', status: 'running' };
    const count = (path: string) => vi.mocked(apiGet).mock.calls.filter(args => args[0] === path).length;
    responses[list] = [record];
    responses[comparison] = { reason: '任务尚未结束' };
    vi.useFakeTimers({toFake: ['setInterval', 'clearInterval']});
    try {
      await act(async () => {render(<WorkbenchPanel token="test-token" kbId="kb-1"/>);});
      await act(async () => {fireEvent.click(screen.getByRole('button', {name: '查看比较'}));});
      expect(screen.getByText('任务尚未结束')).toBeVisible();
      responses[list] = [{...record, status: 'completed'}];
      responses[comparison] = { reason: '两组均已完成' };
      await act(async () => {await vi.advanceTimersByTimeAsync(5000);});
      expect(screen.getByText('两组均已完成')).toBeVisible();
      expect(screen.queryByText('任务尚未结束')).not.toBeInTheDocument();
      expect([count(list), count(comparison), count(balances)]).toEqual([2, 2, 2]);
      await act(async () => {await vi.advanceTimersByTimeAsync(15000);});
      expect([count(list), count(comparison), count(balances)]).toEqual([2, 2, 2]);
    } finally {
      vi.useRealTimers();
    }
  });

  it('mixed 实验必须绑定快照，纯 Agent 实验无需快照', async () => {
    vi.mocked(getDatasets).mockResolvedValue([{ ...datasets[0], kind: 'mixed' }, { ...datasets[1], kind: 'agent' }]);
    vi.mocked(getVersions).mockImplementation(async (_token, id) => [{ ...version, dataset_id: id, kind: id === 'dataset-1' ? 'mixed' : 'agent', snapshot_id: null }]);
    await mount(); await experimentForm();
    expect(screen.getByRole('button', { name: '创建实验' })).toBeDisabled();
    fill('实验知识快照', 'snapshot-1');
    fireEvent.click(screen.getByRole('button', { name: '创建实验' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/experiments`, expect.objectContaining({ snapshot_id: 'snapshot-1' }), 'test-token', expect.any(AbortSignal)));
    await screen.findByText('实验已创建，可在实验记录中启动。');
    fill('实验名称', 'Agent 对照'); fill('实验数据集', 'dataset-2');
    await screen.findByRole('option', { name: '版本 1' }); fill('实验冻结版本', 'version-1');
    expect(screen.queryByLabelText('实验知识快照')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '创建实验' }));
    await waitFor(() => expect(apiPost).toHaveBeenLastCalledWith(`${base}/experiments`, expect.objectContaining({ snapshot_id: null }), 'test-token', expect.any(AbortSignal)));
  });

  it('联合验收允许一个 mixed 任务，显示缺组和原因，切换选择清除旧报告', async () => {
    vi.mocked(getTasks).mockResolvedValue([{ ...task, kind: 'mixed' }, tasks[1], { ...task, id: 'running-task', status: 'running' }]);
    vi.mocked(apiPost).mockResolvedValue({ status: 'inconclusive', groups: { 'core:rag': { status: 'passed' }, 'core:agent': { status: 'passed' } }, missing_groups: ['online:rag', 'online:agent'], reasons: ['acceptance_groups_missing', 'human_review_incomplete'], independent_online_cases: 0, online_counts: { rag: 0, agent: 0 }, candidate_identity: { version: 'candidate-1' } });
    await mount();
    expect(screen.getByRole('button', { name: '检查联合验收' })).toBeDisabled();
    expect(screen.queryByRole('checkbox', { name: /running-task/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('checkbox', { name: /RAG\+Agent.*task-1/ }));
    fireEvent.click(screen.getByRole('button', { name: '检查联合验收' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/acceptance`, { knowledge_base_id: 'kb-1', task_ids: ['task-1'] }, 'test-token', expect.any(AbortSignal)));
    const report = await screen.findByRole('region', { name: '联合验收结果' });
    expect(report).toHaveTextContent('联合验收：证据不足');
    expect(report).toHaveTextContent('回流 RAG'); expect(report).toHaveTextContent('回流 Agent');
    expect(report).toHaveTextContent('随机抽检或重点复核尚未完成');
    expect(screen.getByText(/单个实验比较不代表最终达标/)).toBeVisible();
    fireEvent.click(screen.getByRole('checkbox', { name: /RAG.*task-2/ }));
    expect(screen.queryByRole('region', { name: '联合验收结果' })).not.toBeInTheDocument();
  });

  it('联合验收最多选择四项，等待和错误状态不伪造通过', async () => {
    vi.mocked(getTasks).mockResolvedValue(Array.from({ length: 5 }, (_, i) => ({ ...task, id: `task-${i + 1}` })));
    const pending = deferred<unknown>(); vi.mocked(apiPost).mockImplementation(() => pending.promise as Promise<never>);
    await mount();
    for (let i = 1; i <= 4; i++) fireEvent.click(screen.getByRole('checkbox', { name: new RegExp(`RAG.*task-${i}`) }));
    expect(screen.getByRole('checkbox', { name: /RAG.*task-5/ })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '检查联合验收' }));
    expect(screen.getByRole('button', { name: '检查联合验收' })).toBeDisabled();
    await act(async () => pending.reject(new Error('acceptance_requires_shared_budget_domain')));
    expect(screen.getByRole('alert')).toHaveTextContent('联合验收任务必须属于同一累计预算');
    expect(screen.queryByRole('region', { name: '联合验收结果' })).not.toBeInTheDocument();
  });

  it('未选择知识库时不发请求', () => {
    render(<WorkbenchPanel token="test-token" kbId=""/>);
    expect(screen.getByText('请先选择知识库。')).toBeVisible();
    expect(apiGet).not.toHaveBeenCalled(); expect(getDatasets).not.toHaveBeenCalled();
  });

  it('创建累计预算使用知识库身份，并展示真实结算和预留', async () => {
    await mount(); tab('累计预算');
    expect(screen.getByText('12.5')).toBeVisible(); expect(screen.getByText('3')).toBeVisible();
    fill('预算名称', '验收预算'); fill('累计上限（USD）', '50'); fill('验收预留（USD）', '51');
    expect(screen.getByRole('button', { name: '创建预算' })).toBeDisabled();
    fill('验收预留（USD）', '10');
    fireEvent.click(screen.getByRole('button', { name: '创建预算' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/budgets`, { knowledge_base_id: 'kb-1', name: '验收预算', cap_usd: 50, acceptance_reserve_usd: 10 }, 'test-token', expect.any(AbortSignal)));
    expect(await screen.findByText('累计预算已创建。')).toBeVisible();
  });

  it('创建 Prompt 保留原文，并限定到已约定模块', async () => {
    await mount(); tab('Prompt 版本');
    fill('Prompt 名称', '新的核验策略'); fill('Prompt 模块', 'verification'); fill('Prompt 内容', ' 先核对证据\n再给结论 ');
    fireEvent.click(screen.getByRole('button', { name: '创建 Prompt' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/prompts`, { knowledge_base_id: 'kb-1', name: '新的核验策略', module: 'verification', content: ' 先核对证据\n再给结论 ' }, 'test-token', expect.any(AbortSignal)));
    expect(await screen.findByText('Prompt 版本已创建。')).toBeVisible();
  });

  it('实验通过选择框和高级 JSON 构造准确 A/B 请求，不自动启动', async () => {
    await mount(); await experimentForm();
    expect(screen.getByRole('button', { name: '创建实验' })).toBeEnabled();
    expect(within(screen.getByLabelText('变体 A Prompt')).queryByRole('option', { name: '核验策略一' })).not.toBeInTheDocument();
    fill('变体 A Prompt', 'prompt-generation');
    fireEvent.click(screen.getByText('高级：变体 A 参数')); fireEvent.click(screen.getByText('高级：变体 B 参数'));
    fill('变体 A 参数（JSON 对象）', '{"temperature":0,"custom":{"keep":true}}');
    fill('变体 B 参数（JSON 对象）', '{"temperature":0.2}');
    fill('每个变体重复次数', '2'); fill('实验用途', 'acceptance');
    fireEvent.click(screen.getByRole('button', { name: '创建实验' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/experiments`, {
      knowledge_base_id: 'kb-1', name: '单模块对照', dataset_version_id: 'version-1', snapshot_id: 'snapshot-1', budget_domain_id: 'budget-1',
      mode: 'end_to_end', module: 'generation', purpose: 'acceptance', repeats: 2, max_cost_usd: 2.5, source_task_id: null,
      variants: [{ label: 'A', parameters: { temperature: 0, custom: { keep: true } }, prompt_revision_id: 'prompt-generation' }, { label: 'B', parameters: { temperature: 0.2 }, prompt_revision_id: null }],
    }, 'test-token', expect.any(AbortSignal)));
    expect(apiPost).toHaveBeenCalledTimes(1);
  });

  it('回放必须选择真实来源任务，切换模块清除旧 Prompt 和参数', async () => {
    await mount(); await experimentForm();
    fill('变体 A Prompt', 'prompt-generation'); fill('变体 A 参数（JSON 对象）', '{"temperature":1}');
    fill('实验模块', 'memory'); fill('执行方式', 'replay');
    expect(screen.queryByLabelText('变体 A Prompt')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '创建实验' })).toBeDisabled();
    fill('回放来源任务', 'task-1');
    fireEvent.click(screen.getByRole('button', { name: '创建实验' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/experiments`, expect.objectContaining({ mode: 'replay', module: 'memory', source_task_id: 'task-1', variants: [{ label: 'A', parameters: {}, prompt_revision_id: null }, { label: 'B', parameters: {}, prompt_revision_id: null }] }), 'test-token', expect.any(AbortSignal)));
  });

  it.each(['[]', 'null', '{'])('无效参数 %s 保留输入并拒绝请求', async invalid => {
    await mount(); await experimentForm();
    fireEvent.click(screen.getByText('高级：变体 B 参数')); fill('变体 B 参数（JSON 对象）', invalid);
    fireEvent.click(screen.getByRole('button', { name: '创建实验' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/变体 B 参数.*JSON/);
    expect(apiPost).not.toHaveBeenCalled(); expect(screen.getByLabelText('变体 B 参数（JSON 对象）')).toHaveValue(invalid);
  });

  it('点击启动才调用 start，并按实际对象显示比较依据', async () => {
    await mount();
    fireEvent.click(screen.getByRole('button', { name: '启动实验' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/experiments/experiment-1/start`, {}, 'test-token', expect.any(AbortSignal)));
    await screen.findByRole('button', { name: '查看比较' });
    fireEvent.click(screen.getByRole('button', { name: '查看比较' }));
    const report = await screen.findByRole('region', { name: '已有实验 比较结果' });
    expect(within(report).getByText('知识快照不同')).toBeVisible(); expect(within(report).getByText('否')).toBeVisible();
    expect(within(report).getByText('0.7')).toBeVisible(); expect(within(report).getByText('0.8')).toBeVisible();
  });

  it('空比较响应明确显示暂无字段，不伪造比较结论', async () => {
    responses[`${base}/experiments/experiment-1/comparison`] = {};
    await mount(); fireEvent.click(screen.getByRole('button', { name: '查看比较' }));
    const report = await screen.findByRole('region', { name: '已有实验 比较结果' });
    expect(within(report).getByText('暂无结果字段')).toBeVisible();
    expect(within(report).queryByText('通过')).not.toBeInTheDocument();
  });

  it('请求进行中锁定字段并防重复提交，失败保留编辑内容', async () => {
    const pending = deferred<unknown>(); vi.mocked(apiPost).mockImplementation(() => pending.promise as Promise<never>);
    await mount(); tab('Prompt 版本'); fill('Prompt 名称', '等待中的版本'); fill('Prompt 内容', '保留此输入');
    const button = screen.getByRole('button', { name: '创建 Prompt' }); fireEvent.click(button);
    expect(button).toBeDisabled(); expect(screen.getByLabelText('Prompt 内容')).toBeDisabled();
    fireEvent.submit(button.closest('form')!); expect(apiPost).toHaveBeenCalledTimes(1);
    await act(async () => pending.reject(new Error('创建失败')));
    expect(await screen.findByText('创建失败')).toBeVisible(); expect(screen.getByLabelText('Prompt 内容')).toHaveValue('保留此输入'); expect(button).toBeEnabled();
  });

  it('加载错误可重试，独立 Prompt 功能不被预算失败阻塞', async () => {
    const original = vi.mocked(apiGet).getMockImplementation()!;
    vi.mocked(apiGet).mockImplementation((path, token, signal) => path.includes('/budgets?') ? Promise.reject(new Error('预算列表失败')) : original(path, token, signal));
    await mount(); expect(screen.getByRole('button', { name: '创建实验' })).toBeDisabled();
    expect(screen.getByRole('alert')).toHaveTextContent('预算列表失败');
    tab('Prompt 版本'); fill('Prompt 名称', '独立版本'); fill('Prompt 内容', '可以编辑');
    expect(screen.getByRole('button', { name: '创建 Prompt' })).toBeEnabled();
    tab('累计预算'); vi.mocked(apiGet).mockImplementation(original); fireEvent.click(screen.getByRole('button', { name: '重试预算' }));
    expect(await screen.findByText('12.5')).toBeVisible();
  });
});

describe('工作台运营流程', () => {
  it('采样配置回显服务端已保存的启用状态与目标题集', async () => {
    responses[samplingPath] = { ...defaultPolicy, enabled: true, dataset_id: 'dataset-1' };
    await mount(); tab('采样标注');
    await waitFor(() => expect(screen.getByRole('checkbox', { name: '启用采样' })).toBeChecked());
    expect(screen.getByLabelText('采样目标题集')).toHaveValue('dataset-1');
  });

  it('策略读取缓慢或失败时禁止覆盖，重试后只修改题集，保留服务端采样量', async () => {
    const pending = deferred<unknown>();
    responses[samplingPath] = pending.promise;
    await mount(); tab('采样标注');
    const save = screen.getByRole('button', { name: '保存采样策略' });
    expect(screen.getByText('正在加载采样策略…')).toBeVisible();
    expect(save).toBeDisabled();
    expect(screen.getByRole('checkbox', { name: '启用采样' })).toBeDisabled();
    fireEvent.submit(save.closest('form')!);
    await act(async () => pending.reject(new Error('暂时不可用')));
    expect(await screen.findByText(/采样策略加载失败：暂时不可用/)).toBeVisible();
    expect(save).toBeDisabled();
    fireEvent.submit(save.closest('form')!);
    expect(apiPost).not.toHaveBeenCalled();

    responses[samplingPath] = { ...defaultPolicy, enabled: true, dataset_id: 'dataset-1', target_size: 360 };
    fireEvent.click(screen.getByRole('button', { name: '重试采样策略' }));
    await waitFor(() => expect(save).toBeEnabled());
    expect(screen.getByText(/目标为 360 条/)).toBeVisible();
    expect(screen.getByLabelText('采样目标题集')).toHaveValue('dataset-1');
    fill('采样目标题集', 'dataset-2');
    fireEvent.click(save);
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/sampling`, {
      knowledge_base_id: 'kb-1', enabled: true, target_size: 360, dataset_id: 'dataset-2',
    }, 'test-token', expect.any(AbortSignal)));
  });

  it('保存后重新读取服务端自动创建的题集，刷新期间不能再次提交', async () => {
    await mount(); tab('采样标注');
    const save = screen.getByRole('button', { name: '保存采样策略' });
    await waitFor(() => expect(save).toBeEnabled());
    const refresh = deferred<unknown>();
    responses[samplingPath] = refresh.promise;
    fireEvent.click(screen.getByRole('checkbox', { name: '启用采样' }));
    fireEvent.click(save);
    await screen.findByText('采样策略已保存。');
    expect(save).toBeDisabled();
    fireEvent.submit(save.closest('form')!);
    expect(apiPost).toHaveBeenCalledTimes(1);
    await act(async () => refresh.resolve({ ...defaultPolicy, enabled: true, dataset_id: 'dataset-2' }));
    expect(screen.getByLabelText('采样目标题集')).toHaveValue('dataset-2');
    expect(save).toBeEnabled();
  });

  it('知识库切换后拒绝错库策略，旧请求晚到也不会覆盖当前采样配置', async () => {
    const old = deferred<unknown>();
    responses[samplingPath] = old.promise;
    const view = await mount(); tab('采样标注');
    const oldSignal = vi.mocked(apiGet).mock.calls.find(([path]) => path === samplingPath)![2]!;
    for (const endpoint of ['budgets', 'prompts', 'experiments', 'samples']) responses[`${base}/${endpoint}?knowledge_base_id=kb-2`] = [];
    const newPath = `${base}/sampling?knowledge_base_id=kb-2`;
    responses[newPath] = defaultPolicy;
    view.rerender(<WorkbenchPanel token="test-token" kbId="kb-2"/>);
    tab('采样标注');
    expect(oldSignal.aborted).toBe(true);
    expect(await screen.findByText(/未获取到当前知识库的完整采样策略/)).toBeVisible();
    const save = screen.getByRole('button', { name: '保存采样策略' });
    expect(save).toBeDisabled();
    responses[newPath] = { ...defaultPolicy, knowledge_base_id: 'kb-2', target_size: 700 };
    fireEvent.click(screen.getByRole('button', { name: '重试采样策略' }));
    await waitFor(() => expect(save).toBeEnabled());
    await act(async () => old.resolve({ ...defaultPolicy, enabled: true, target_size: 240 }));
    expect(screen.getByText(/目标为 700 条/)).toBeVisible();
    expect(screen.getByRole('checkbox', { name: '启用采样' })).not.toBeChecked();
    fireEvent.click(screen.getByRole('checkbox', { name: '启用采样' }));
    fireEvent.click(save);
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/sampling`, {
      knowledge_base_id: 'kb-2', enabled: true, target_size: 700, dataset_id: null,
    }, 'test-token', expect.any(AbortSignal)));
  });

  it('默认采样让服务端沿用或创建 mixed 回流集合', async () => {
    await mount(); tab('采样标注'); await screen.findByRole('heading', { name: '回流问题' });
    fireEvent.click(screen.getByRole('checkbox', { name: '启用采样' }));
    fireEvent.click(screen.getByRole('button', { name: '保存采样策略' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/sampling`, { knowledge_base_id: 'kb-1', enabled: true, target_size: 100, dataset_id: null }, 'test-token', expect.any(AbortSignal)));
  });
  it('失败 Case 必选归因后创建问题并刷新原列表，成功题不列入', async () => {
    vi.mocked(getTasks).mockResolvedValue([{ ...task, results: [...task.results, { case_id: 'passed-case', question: '成功题', quality: { status: 'passed' } }, { case_id: 'error-case', question: '执行错误', error: 'model_error' }] }]);
    await mount(); tab('问题闭环'); await screen.findByLabelText('问题 case-1 状态');
    fill('问题来源任务', 'task-1');
    expect(screen.queryByRole('option', { name: /成功题/ })).not.toBeInTheDocument();
    expect(screen.getByRole('option', { name: '执行错误 · error-case' })).toBeInTheDocument();
    fill('失败题目', 'case-1');
    expect(screen.getByRole('button', { name: '创建评测问题' })).toBeDisabled();
    expect(within(screen.getByLabelText('问题归因')).getAllByRole('option').map(row => row.getAttribute('value'))).toEqual(['', 'knowledge', 'reasoning', 'engineering', 'evaluation']);
    fill('问题归因', 'reasoning'); fill('新问题说明', '回答遗漏恢复前检查');
    const before = vi.mocked(apiGet).mock.calls.filter(([path]) => path === `${base}/issues?knowledge_base_id=kb-1`).length;
    fireEvent.click(screen.getByRole('button', { name: '创建评测问题' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/tasks/task-1/issues`, { case_id: 'case-1', category: 'reasoning', note: '回答遗漏恢复前检查' }, 'test-token', expect.any(AbortSignal)));
    await waitFor(() => expect(vi.mocked(apiGet).mock.calls.filter(([path]) => path === `${base}/issues?knowledge_base_id=kb-1`)).toHaveLength(before + 1));
    expect(screen.getByLabelText('失败题目')).toHaveValue('');
  });
  it('采样配置与采集使用准确接口，返回结果保持可见', async () => {
    vi.mocked(apiPost).mockResolvedValue({ collected: 4, pending: 4 });
    await mount(); tab('采样标注'); await screen.findByRole('heading', { name: '回流问题' });
    fill('采样目标题集', 'dataset-1'); fireEvent.click(screen.getByRole('checkbox', { name: '启用采样' }));
    fireEvent.click(screen.getByRole('button', { name: '保存采样策略' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/sampling`, { knowledge_base_id: 'kb-1', enabled: true, target_size: 100, dataset_id: 'dataset-1' }, 'test-token', expect.any(AbortSignal)));
    await waitFor(() => expect(screen.getByRole('button', { name: '立即采集' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '立即采集' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/sampling/kb-1/collect`, {}, 'test-token', expect.any(AbortSignal)));
    expect(await screen.findByRole('region', { name: '采集结果' })).toHaveTextContent('4');
  });

  it('完整标注对象保留高级字段和证据，非法 JSON 不提交', async () => {
    await mount(); tab('采样标注'); await screen.findByLabelText('样本 sample-1 标注（Case JSON）');
    fill('样本 sample-1 标注（Case JSON）', '[]'); fireEvent.click(screen.getByRole('button', { name: '保存标注' }));
    expect(await screen.findByText('样本标注必须是 JSON 对象。')).toBeVisible(); expect(requestJson).not.toHaveBeenCalled();
    const annotation = { ...sample.annotation, expected_answer: '更新的参考答案' };
    fill('样本 sample-1 标注（Case JSON）', JSON.stringify(annotation)); fireEvent.click(screen.getByRole('button', { name: '保存标注' }));
    await waitFor(() => expect(requestJson).toHaveBeenCalledWith('PUT', `${base}/samples/sample-1`, { annotation }, { token: 'test-token', signal: expect.any(AbortSignal) }));
  });

  it('人工复核展示抽检分组和一致率，并提交三维与核心风险判定', async () => {
    await mount(); await selectReview();
    expect(screen.getByRole('region', { name: '人机一致率' })).toHaveTextContent('0.8');
    expect(screen.getByRole('region', { name: '机器结果' })).toHaveTextContent('如何恢复服务？');
    expect(screen.getByRole('option', { name: 'case-1 · 随机抽检 · 重点复核' })).toBeInTheDocument();
    fill('过程评分', '85'); fill('结果评分', '70'); fill('表达评分', '95'); fill('核心结果判定', 'true'); fill('风险检查判定', 'false'); fill('人工复核理由', '执行结果正确，但泄露敏感信息');
    fireEvent.click(screen.getByRole('button', { name: '提交人工复核' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/tasks/task-1/reviews`, { case_id: 'case-1', quality: { dimensions: { process: 85, result: 70, expression: 95 }, core_pass: true, risk_pass: false }, reason: '执行结果正确，但泄露敏感信息' }, 'test-token', expect.any(AbortSignal)));
  });

  it('未知评分不被填为零，零分保留，必须说明理由', async () => {
    await mount(); await selectReview();
    expect(screen.getByRole('button', { name: '提交人工复核' })).toBeDisabled();
    fill('过程评分', '101'); fill('人工复核理由', '缺少结果证据'); expect(screen.getByRole('button', { name: '提交人工复核' })).toBeDisabled();
    fill('过程评分', '0'); fireEvent.click(screen.getByRole('button', { name: '提交人工复核' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith(`${base}/tasks/task-1/reviews`, expect.objectContaining({ quality: { dimensions: { process: 0, result: null, expression: null }, core_pass: null, risk_pass: null } }), 'test-token', expect.any(AbortSignal)));
  });

  it('更新问题保留修复记录并关联回归任务，JSON 错误保持可编辑', async () => {
    await mount(); tab('问题闭环'); await screen.findByLabelText('问题 case-1 状态');
    fill('问题 case-1 状态', 'fixed'); fill('问题 case-1 回归任务', 'task-2'); fill('问题 case-1 处理说明', '已修复并安排回归');
    fireEvent.click(screen.getByText('高级：修复记录')); fill('问题 case-1 修复记录（JSON 对象）', 'null'); fireEvent.click(screen.getByRole('button', { name: '保存问题处理' }));
    expect(await screen.findByText('修复记录必须是 JSON 对象。')).toBeVisible(); expect(requestJson).not.toHaveBeenCalled();
    fill('问题 case-1 修复记录（JSON 对象）', '{"version":"new-version","custom":[1,2]}'); fireEvent.click(screen.getByRole('button', { name: '保存问题处理' }));
    await waitFor(() => expect(requestJson).toHaveBeenCalledWith('PUT', `${base}/issues/issue-1`, { status: 'fixed', fix: { version: 'new-version', custom: [1, 2] }, regression_task_id: 'task-2', note: '已修复并安排回归' }, { token: 'test-token', signal: expect.any(AbortSignal) }));
  });
});

describe('异步响应隔离', () => {
  it('切换知识库取消旧加载并隔离响应与旧表单', async () => {
    const oldBudget = deferred<unknown>();
    const original = vi.mocked(apiGet).getMockImplementation()!;
    vi.mocked(apiGet).mockImplementation((path, token, signal) => path === `${base}/budgets?knowledge_base_id=kb-1` ? oldBudget.promise as Promise<never> : original(path, token, signal));
    for (const endpoint of ['budgets', 'prompts', 'experiments']) responses[`${base}/${endpoint}?knowledge_base_id=kb-2`] = endpoint === 'budgets' ? [{ ...budget, id: 'budget-2', name: '知识库二预算' }] : [];
    const view = render(<WorkbenchPanel token="test-token" kbId="kb-1"/>);
    fill('实验名称', '旧知识库未保存实验');
    const oldSignal = vi.mocked(apiGet).mock.calls.find(([path]) => path.includes('/budgets?'))![2]!;
    view.rerender(<WorkbenchPanel token="test-token" kbId="kb-2"/>);
    expect(await screen.findByRole('option', { name: '知识库二预算' })).toBeInTheDocument();
    expect(oldSignal.aborted).toBe(true); expect(screen.getByLabelText('实验名称')).toHaveValue('');
    await act(async () => oldBudget.resolve([{ ...budget, name: '迟到的旧预算' }]));
    expect(screen.queryByText('迟到的旧预算')).not.toBeInTheDocument(); expect(screen.getByRole('option', { name: '知识库二预算' })).toBeInTheDocument();
  });

  it('切换知识库后的旧写响应不清空新输入、不触发旧知识库刷新', async () => {
    const pending = deferred<unknown>(); vi.mocked(apiPost).mockImplementation(() => pending.promise as Promise<never>);
    const view = await mount(); tab('Prompt 版本'); fill('Prompt 名称', '旧版本'); fill('Prompt 内容', '旧内容'); fireEvent.click(screen.getByRole('button', { name: '创建 Prompt' }));
    const signal = vi.mocked(apiPost).mock.calls[0][3]!;
    for (const endpoint of ['budgets', 'prompts', 'experiments']) responses[`${base}/${endpoint}?knowledge_base_id=kb-2`] = [];
    view.rerender(<WorkbenchPanel token="test-token" kbId="kb-2"/>); tab('Prompt 版本'); fill('Prompt 名称', '新知识库输入');
    await act(async () => pending.resolve({ id: 'old-created' }));
    expect(signal.aborted).toBe(true); expect(screen.getByLabelText('Prompt 名称')).toHaveValue('新知识库输入'); expect(screen.queryByText('Prompt 版本已创建。')).not.toBeInTheDocument();
    expect(vi.mocked(apiGet).mock.calls.filter(([path]) => path === `${base}/prompts?knowledge_base_id=kb-1`)).toHaveLength(1);
  });

  it('切换题集后丢弃迟到版本并清空原冻结版本', async () => {
    const pending = deferred<Awaited<ReturnType<typeof getVersions>>>();
    vi.mocked(getVersions).mockImplementation((_token, id) => id === 'dataset-1' ? pending.promise : Promise.resolve([{ ...version, id: 'version-2', dataset_id: 'dataset-2', version_no: 2 }]));
    await mount(); fill('实验数据集', 'dataset-1');
    const signal = vi.mocked(getVersions).mock.calls[0][2]!;
    fill('实验数据集', 'dataset-2'); await screen.findByRole('option', { name: '版本 2' });
    await act(async () => pending.resolve([version]));
    expect(signal.aborted).toBe(true); expect(screen.queryByRole('option', { name: '版本 1' })).not.toBeInTheDocument(); expect(screen.getByLabelText('实验冻结版本')).toHaveValue('');
  });

  it('切换复核任务后旧抽检响应不能覆盖新题目', async () => {
    const pending = deferred<unknown>(); const original = vi.mocked(apiGet).getMockImplementation()!;
    vi.mocked(apiGet).mockImplementation((path, token, signal) => path === `${base}/tasks/task-1/reviews` ? pending.promise as Promise<never> : original(path, token, signal));
    await mount(); tab('人工复核'); fill('复核任务', 'task-1');
    const signal = vi.mocked(apiGet).mock.calls.find(([path]) => path === `${base}/tasks/task-1/reviews`)![2]!;
    fill('复核任务', 'task-2'); await screen.findByRole('option', { name: 'task-2-case · 随机抽检' });
    await act(async () => pending.resolve(review));
    expect(signal.aborted).toBe(true); expect(screen.queryByRole('option', { name: /case-1/ })).not.toBeInTheDocument(); expect(screen.getByRole('option', { name: 'task-2-case · 随机抽检' })).toBeInTheDocument();
  });
});
