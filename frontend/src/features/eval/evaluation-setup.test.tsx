import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { getBudgetDomains, getVersions, type Dataset, type DatasetVersion } from '@/lib/api/domains/evaluation-platform';
import { EvaluationSetup } from './evaluation-setup';

vi.mock('@/lib/api/domains/evaluation-platform', () => ({ getBudgetDomains: vi.fn(), getVersions: vi.fn() }));
const dataset: Dataset = { id: 'd', name: '冻结题集', kind: 'rag', knowledge_base_id: 'kb', draft_cases: [] };
const version: DatasetVersion = { id: 'v', dataset_id: 'd', version_no: 1, kind: 'rag', evaluation_config: { dataset_role: 'core' }, cases: [{ case_id: 'c1', question: '第一题' }, { case_id: 'c2', question: '第二题' }], snapshot_id: 'snapshot', dataset_hash: 'hash' };
beforeEach(() => {
  vi.mocked(getVersions).mockResolvedValue([version]);
  vi.mocked(getBudgetDomains).mockResolvedValue([{ id: 'budget', name: '累计预算一', cap_usd: 100, acceptance_reserve_usd: 30, spent_usd: 5, reserved_usd: 0 }]);
});
async function setup(kind: Dataset['kind'] = 'rag', mode: 'run' | 'policy' = 'run') {
  vi.mocked(getVersions).mockResolvedValue([{ ...version, kind, snapshot_id: kind === 'rag' ? 'snapshot' : null }]);
  const onSubmit = vi.fn().mockResolvedValue(undefined);
  render(<EvaluationSetup token="test" kbId="kb" datasets={[{ ...dataset, kind }]} snapshots={[]} tasks={[]} mode={mode} busy={false} onSubmit={onSubmit}/>);
  fireEvent.change(screen.getByLabelText('数据集'), { target: { value: 'd' } });
  await screen.findByRole('option', { name: /版本 1/ });
  fireEvent.change(screen.getByLabelText('冻结版本'), { target: { value: 'v' } });
  fireEvent.change(screen.getByLabelText('单次预算（USD）'), { target: { value: '3.5' } });
  return onSubmit;
}
describe('运行配置合同', () => {
  it('提交累计预算、用途和真实选定 case_ids', async () => {
    const onSubmit = await setup();
    fireEvent.change(screen.getByLabelText('累计预算归属'), { target: { value: 'budget' } });
    fireEvent.change(screen.getByLabelText('运行题目范围'), { target: { value: 'selected' } });
    expect(screen.getByRole('button', { name: '提交后台评测' })).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox', { name: '第二题 · c2' }));
    fireEvent.click(screen.getByRole('button', { name: '提交后台评测' }));
    expect(onSubmit).toHaveBeenCalledWith({ dataset_version_id: 'v', snapshot_id: 'snapshot', max_cost_usd: 3.5, run_generation: false, baseline_run_id: null, budget_domain_id: 'budget', purpose: 'development', case_ids: ['c2'] });
  });
  it('最终验收清除部分题目选择并提交完整题集', async () => {
    const onSubmit = await setup();
    fireEvent.change(screen.getByLabelText('运行题目范围'), { target: { value: 'selected' } });
    fireEvent.click(screen.getByRole('checkbox', { name: '第一题 · c1' }));
    fireEvent.change(screen.getByLabelText('任务用途'), { target: { value: 'acceptance' } });
    expect(screen.getByLabelText('运行题目范围')).toBeDisabled();
    expect(screen.getByRole('button', { name: '提交后台评测' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('累计预算归属'), { target: { value: 'budget' } });
    fireEvent.click(screen.getByRole('checkbox', { name: '生成与 Judge 评分' }));
    expect(screen.queryByRole('checkbox', { name: '第一题 · c1' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '提交后台评测' }));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ purpose: 'acceptance', case_ids: null }));
  });
  it.each(['agent', 'agent_contract'] as const)('%s 使用无快照场景并启用生成', async kind => {
    const onSubmit = await setup(kind);
    expect(screen.queryByLabelText('知识快照覆盖（可选）')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '提交后台评测' }));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ snapshot_id: null, run_generation: true }));
  });
  it('mixed 缺快照不允许提交，有默认快照时完整透传', async () => {
    const onSubmit = await setup('mixed');
    expect(screen.getByLabelText('知识快照覆盖（可选）')).toBeVisible();
    expect(screen.getByRole('button', { name: '提交后台评测' })).toBeDisabled();
    vi.mocked(getVersions).mockResolvedValue([{ ...version, kind: 'mixed' }]);
    fireEvent.change(screen.getByLabelText('数据集'), { target: { value: '' } });
    fireEvent.change(screen.getByLabelText('数据集'), { target: { value: 'd' } });
    await screen.findByRole('option', { name: /版本 1/ });
    fireEvent.change(screen.getByLabelText('冻结版本'), { target: { value: 'v' } });
    expect(screen.getByRole('button', { name: '提交后台评测' })).toBeDisabled();
    fireEvent.click(screen.getByLabelText('生成与 Judge 评分'));
    fireEvent.click(screen.getByRole('button', { name: '提交后台评测' }));
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ snapshot_id: 'snapshot', run_generation: true }));
  });
  it('自动回归不提交 Task 专属字段', async () => {
    const onSubmit = await setup('rag', 'policy');
    expect(screen.queryByLabelText('任务用途')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('累计预算归属')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '保存关闭的回归规则' }));
    expect(onSubmit).toHaveBeenCalledWith({ dataset_version_id: 'v', snapshot_id: 'snapshot', max_cost_usd: 3.5, run_generation: false, baseline_run_id: null });
  });
  it('切换版本清空旧 case_ids，迟到的题集版本不覆盖当前选择', async () => {
    let resolve!: (versions: DatasetVersion[]) => void;
    vi.mocked(getVersions).mockImplementation((_t, id) => id === 'slow' ? new Promise(done => { resolve = done; }) : Promise.resolve([version]));
    render(<EvaluationSetup token="test" kbId="kb" datasets={[dataset, { ...dataset, id: 'slow', name: '旧题集' }]} snapshots={[]} tasks={[]} mode="run" busy={false} onSubmit={vi.fn()}/>);
    fireEvent.change(screen.getByLabelText('数据集'), { target: { value: 'slow' } });
    fireEvent.change(screen.getByLabelText('数据集'), { target: { value: 'd' } });
    await screen.findByRole('option', { name: /版本 1/ });
    fireEvent.change(screen.getByLabelText('冻结版本'), { target: { value: 'v' } });
    fireEvent.change(screen.getByLabelText('运行题目范围'), { target: { value: 'selected' } });
    fireEvent.click(screen.getByRole('checkbox', { name: '第一题 · c1' }));
    await act(async () => resolve([{ ...version, id: 'old', version_no: 9 }]));
    expect(screen.queryByRole('option', { name: /版本 9/ })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('冻结版本'), { target: { value: '' } });
    expect(screen.getByLabelText('运行题目范围')).toHaveValue('all');
  });
});
