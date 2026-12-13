import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { UnsavedChangesProvider } from '@/components/unsaved-changes-provider';
import { getVersions, publishDataset, saveDataset, type Dataset, type DatasetVersion, type EvaluationConfig } from '@/lib/api/domains/evaluation-platform';
import { DatasetManager } from './dataset-manager';

vi.mock('@/lib/api/domains/documents', () => ({ listDocuments: vi.fn().mockResolvedValue([]) }));
vi.mock('@/lib/api/domains/evaluation-platform', () => ({ getVersions: vi.fn(), saveDataset: vi.fn(), publishDataset: vi.fn(), exportDatasetVersion: vi.fn() }));
const config: EvaluationConfig = { contract_version: 'evaluation-quality/v1', dataset_role: 'core', case_pass_score: 80, weights: { rag: { process: 20, result: 60, expression: 20 }, agent: { process: 40, result: 50, expression: 10 } } };
const dataset: Dataset = { id: 'dataset', name: '现有题集', kind: 'rag', knowledge_base_id: 'kb', draft_cases: [], evaluation_config: config };
const version: DatasetVersion = { id: 'version', dataset_id: 'dataset', kind: 'rag', version_no: 1, cases: [], snapshot_id: 'snapshot', dataset_hash: 'hash', evaluation_config: config };
beforeEach(() => {
  vi.clearAllMocks(); sessionStorage.clear();
  vi.mocked(getVersions).mockResolvedValue([version]);
  vi.mocked(saveDataset).mockImplementation(async (_token, body) => ({ ...body, id: 'dataset' }));
  vi.mocked(publishDataset).mockResolvedValue(version);
});
function fill(label: string, value: string) { fireEvent.change(screen.getByLabelText(label), { target: { value } }); }
function mount() { return render(<UnsavedChangesProvider><DatasetManager token="test" kbId="kb" datasets={[dataset]} snapshots={[]} canManage refresh={vi.fn().mockResolvedValue(undefined)}/></UnsavedChangesProvider>); }

describe('数据集配置集成', () => {
  it('校验并保存评分配置，已有发布版本保留冻结值', async () => {
    mount(); fill('编辑草稿', 'dataset');
    await screen.findByText(/集合用途：核心集合 · 单题通过分数：80/);
    fireEvent.click(screen.getByText('维度权重')); fill('RAG 结果权重', '59');
    expect(screen.getByRole('button', { name: '保存草稿' })).toBeDisabled();
    fill('RAG 结果权重', '60'); fill('集合用途', 'online'); fill('单题通过分数', '85');
    fireEvent.click(screen.getByRole('button', { name: '保存草稿' }));
    await waitFor(() => expect(saveDataset).toHaveBeenCalledWith('test', expect.objectContaining({ evaluation_config: { ...config, dataset_role: 'online', case_pass_score: 85 } }), 'dataset'));
    await screen.findByText('草稿已保存，可发布不可变版本。');
    expect(screen.getByText(/集合用途：核心集合 · 单题通过分数：80/)).toBeVisible();
    expect(screen.getByLabelText('单题通过分数')).toHaveValue(85);
  });
  it('导入 mixed 保留每 Case kind、turns 和高级字段；发布必须有快照', async () => {
    mount(); fill('数据集名称', '回流混合集'); fireEvent.click(screen.getByText('导入与高级 JSON 编辑'));
    const cases = [{ case_id: 'r', kind: 'rag', question: 'RAG', custom: { keep: true }, turns: [{ question: '追问', expected_answer: '答复' }] }, { case_id: 'a', kind: 'agent', question: 'Agent', expected: { final_status: 'completed', write_calls: 0 } }];
    const imported = { kind: 'mixed', cases, evaluation_config: { ...config, dataset_role: 'online' } };
    const file = new File(['fixture'], 'mixed.json', { type: 'application/json' });
    Object.defineProperty(file, 'text', { value: async () => JSON.stringify(imported) });
    fireEvent.change(screen.getByLabelText('导入题集 JSON'), { target: { files: [file] } });
    await screen.findByText('已导入草稿，请检查标注并保存。');
    expect(screen.getByLabelText('执行类型')).toHaveValue('mixed');
    expect(screen.getByLabelText('集合用途')).toHaveValue('online');
    fireEvent.click(screen.getByRole('button', { name: '保存草稿' }));
    await waitFor(() => expect(saveDataset).toHaveBeenCalledWith('test', expect.objectContaining({ kind: 'mixed', draft_cases: cases, evaluation_config: imported.evaluation_config }), undefined));
    await screen.findByText('草稿已保存，可发布不可变版本。');
    expect(screen.getByLabelText('默认知识快照')).toBeVisible();
    expect(screen.getByRole('button', { name: '发布版本' })).toBeDisabled();
  });
  it('Agent 场景创建保存后无需快照发布', async () => {
    mount(); fill('数据集名称', 'Agent 开发场景'); fill('执行类型', 'agent'); fill('集合用途', 'development');
    fill('评测问题', '查询工单'); fill('参考答案', '工单处于待处理');
    const expected = { tool: 'get_ticket', arguments: { ticket_key: 'IT-101' }, final_status: 'completed', write_calls: 0, ticket_fields: { key: 'IT-101', status: 'open' } };
    fill('预期业务结果（JSON 对象）', JSON.stringify(expected));
    fireEvent.click(screen.getByRole('button', { name: '加入草稿' }));
    fireEvent.click(screen.getByRole('button', { name: '保存草稿' }));
    await screen.findByText('草稿已保存，可发布不可变版本。');
    expect(saveDataset).toHaveBeenCalledWith('test', expect.objectContaining({ kind: 'agent', evaluation_config: { ...config, dataset_role: 'development' }, draft_cases: [expect.objectContaining({ expected })] }), undefined);
    expect(screen.queryByLabelText('默认知识快照')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '发布版本' }));
    await waitFor(() => expect(publishDataset).toHaveBeenCalledWith('test', 'dataset', null));
  });
  it('含 knowledge_mode=snapshot 的 Agent 题集要求绑定快照，且含派生线上样本时不落浏览器缓存', async () => {
    mount(); fill('数据集名称', 'Agent知识联动与回流'); fill('执行类型', 'agent');
    fireEvent.click(screen.getByText('导入与高级 JSON 编辑'));
    const derivedSnapshotCases = [{
      case_id: 'sample:123',
      source_sample_id: '00000000-0000-0000-0000-000000000123',
      knowledge_mode: 'snapshot',
      question: '脱敏用户问题',
      expected_answer: '参考答复',
      evidence_anchors: [{ document_id: '00000000-0000-0000-0000-000000000001', quote: '原文锚点' }],
      expected: { tool: 'get_ticket', arguments: { ticket_key: 'IT-101' }, final_status: 'completed', write_calls: 0, ticket_fields: { 'IT-101': { status: 'open' } } },
    }];
    fill('题目与标注（JSON 数组）', JSON.stringify(derivedSnapshotCases));
    expect(screen.getByLabelText('默认知识快照')).toBeVisible();
    expect(screen.getByRole('button', { name: '发布版本' })).toBeDisabled();
    expect(sessionStorage.getItem('eval-draft:kb')).toBeNull();
  });
});
