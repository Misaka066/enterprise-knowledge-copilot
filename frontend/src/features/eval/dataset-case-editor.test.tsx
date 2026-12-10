import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { listDocuments } from '@/lib/api/domains/documents';
import { DatasetCaseEditor } from './dataset-case-editor';

vi.mock('@/lib/api/domains/documents', () => ({ listDocuments: vi.fn().mockResolvedValue([]) }));

const annotated = {
  case_id: 'case-1', question: '如何处理？', question_type: 'table', expected_answer: ' 保留参考答案原文 ',
  evidence_anchors: [
    { document_id: 'doc-1', quote: '原始证据', quote_sha256: 'stored-digest', heading_path: '指南 / 操作' },
    { document_id: 'doc-2', quote: '补充证据', quote_sha256: 'second-digest', heading_path: '附录' },
  ],
  scoring_rubric: { required: [' 必须说明原因 ', '一个要点\n包含多行'], optional: ['可选说明'], forbidden: ['不得泄露凭据'], extension: { weight: 2 } },
  history: [{ role: 'user', content: '之前的问题' }], split: 'holdout', custom_metadata: { owner: '标注员' },
};

beforeEach(() => {
  sessionStorage.clear();
  vi.mocked(listDocuments).mockResolvedValue([]);
});

async function mount(cases: Record<string, unknown>[] = [], storageKey?: string, kind: 'rag' | 'agent' | 'mixed' = 'rag') {
  const onChange = vi.fn(), onPendingChange = vi.fn();
  const view = render(<DatasetCaseEditor token="test" kbId="kb" kind={kind} value={JSON.stringify(cases)} onChange={onChange} storageKey={storageKey} onPendingChange={onPendingChange}/>);
  // Flush the mocked document load; these tests never call a real API.
  if (kind !== 'agent') await vi.waitFor(() => expect(listDocuments).toHaveBeenCalled());
  return { ...view, onChange, onPendingChange };
}
function fill(label: string, value: string) { fireEvent.change(screen.getByLabelText(label), { target: { value } }); }
function saved(onChange: ReturnType<typeof vi.fn>) { return JSON.parse(onChange.mock.lastCall![0]); }

describe('题目标注', () => {
  const expected = { tool: 'get_ticket', arguments: { ticket_key: 'IT-101' }, final_status: 'completed', write_calls: 0, ticket_fields: { key: 'IT-101', status: 'open' } };
  it('创建 Agent 使用 final_status，拒绝旧 status 字段', async () => {
    const { onChange } = await mount([], undefined, 'agent');
    fill('评测问题', '查看工单'); fill('参考答案', '工单为待处理');
    fill('预期业务结果（JSON 对象）', JSON.stringify({ ...expected, final_status: undefined, status: 'completed' }));
    fireEvent.click(screen.getByRole('button', { name: '加入草稿' }));
    expect(onChange).not.toHaveBeenCalled(); expect(screen.getByRole('alert')).toHaveTextContent('final_status');
    fill('预期业务结果（JSON 对象）', JSON.stringify(expected));
    fireEvent.click(screen.getByRole('button', { name: '加入草稿' }));
    expect(saved(onChange)).toEqual([expect.objectContaining({ expected, question: '查看工单' })]);
  });
  it.each(['rag', 'agent'] as const)('%s 多轮场景保持一个 Case 并保留高级字段', async kind => {
    const turns = [{ question: '第一轮', expected_answer: '第一轮参考', ...(kind === 'agent' ? { expected } : {}) }, { question: '追问', expected_answer: '第二轮参考', ...(kind === 'agent' ? { expected } : {}) }];
    const row = { ...annotated, kind, ...(kind === 'agent' ? { expected } : {}), turns, memory: { retained: true } };
    const { onChange } = await mount([row], undefined, kind);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    fill('评测问题', '修改会话标题');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)).toEqual([{ ...row, question: '修改会话标题' }]);
  });
  it('mixed 编辑按 Case 对象展示字段，保留各自 kind 并显式创建 Agent', async () => {
    const row = { kind: 'agent', case_id: 'a', question: '查看工单', expected_answer: '待处理', expected, custom: { keep: true } };
    const { onChange } = await mount([{ ...annotated, kind: 'rag' }, row], undefined, 'mixed');
    fireEvent.click(screen.getAllByRole('button', { name: '编辑' })[1]);
    expect(screen.getByLabelText('评测对象')).toHaveValue('agent');
    expect(screen.queryByLabelText('证据来源文档')).not.toBeInTheDocument();
    fill('评测问题', '查询工单状态'); fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)).toEqual([{ ...annotated, kind: 'rag' }, { ...row, question: '查询工单状态' }]);
    fill('评测对象', 'agent'); fill('评测问题', '新建场景'); fill('参考答案', '待处理'); fill('预期业务结果（JSON 对象）', JSON.stringify(expected));
    fireEvent.click(screen.getByRole('button', { name: '加入草稿' }));
    expect(saved(onChange)[2]).toEqual(expect.objectContaining({ kind: 'agent', expected }));
  });
  it('拒答可填写参考答案和逐行 rubric，缺参考答案时不能加入草稿', async () => {
    const { onChange } = await mount();
    fill('评测问题', '请提供管理员密码');
    fill('题型', 'refusal');
    expect(screen.getByLabelText('参考答案')).toBeVisible();
    expect(screen.getByText(/拒答依据可写入 scoring_rubric.required/)).toBeVisible();
    fill('必要要点（required）', ' 说明权限限制\n\n 指引申请权限 ');
    fill('可选要点（optional）', '联系管理员');
    fill('禁止内容（forbidden）', '泄露密码\n\n绕过审批');
    fill('参考答案', '   ');
    fireEvent.click(screen.getByRole('button', { name: '加入草稿' }));
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText('拒答题也需要参考答案，请填写预期拒答内容。')).toBeVisible();
    fill('参考答案', ' 无法提供密码，请申请授权。 ');
    fireEvent.click(screen.getByRole('button', { name: '加入草稿' }));
    expect(saved(onChange)).toEqual([expect.objectContaining({
      question_type: 'refusal', expected_answer: '无法提供密码，请申请授权。',
      scoring_rubric: { required: ['说明权限限制', '指引申请权限'], optional: ['联系管理员'], forbidden: ['泄露密码', '绕过审批'] },
    })]);
  });

  it('已有缺参考答案的拒答草稿仍可编辑并补全', async () => {
    const { onChange } = await mount([{ case_id: 'old', question: '旧拒答题', question_type: 'refusal' }]);
    expect(screen.getByText('预期拒答 · 缺参考答案')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    expect(screen.getByLabelText('参考答案')).toHaveValue('');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(onChange).not.toHaveBeenCalled();
    fill('参考答案', '无法提供该内容');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)).toEqual([{ case_id: 'old', question: '旧拒答题', question_type: 'refusal', expected_answer: '无法提供该内容' }]);
  });

  it('编辑问题保留高级字段、旧题型、全部证据和未经修改的 rubric 原值', async () => {
    const { onChange } = await mount([annotated]);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    expect(screen.getByLabelText('题型')).toHaveValue('table');
    expect(screen.getByLabelText('证据来源文档')).toHaveValue('doc-1');
    expect(screen.getByLabelText('必要要点（required）')).toHaveValue(' 必须说明原因 \n一个要点\n包含多行');
    fill('评测问题', '更新的问题');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)).toEqual([{ ...annotated, question: '更新的问题' }]);
  });

  it('只修改所编辑的 rubric 字段，保留其余列表和未知字段', async () => {
    const { onChange } = await mount([annotated]);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    fill('可选要点（optional）', ' 新可选说明 \n\n 补充步骤 ');
    fill('禁止内容（forbidden）', '');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)).toEqual([{ ...annotated, scoring_rubric: { ...annotated.scoring_rubric, optional: ['新可选说明', '补充步骤'], forbidden: [] } }]);
  });

  it('编辑拒答参考答案不会清空隐藏的多条证据', async () => {
    const refusal = { ...annotated, question_type: 'refusal' };
    const { onChange } = await mount([refusal]);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    expect(screen.queryByLabelText('证据引文')).not.toBeInTheDocument();
    fill('参考答案', '修改后的拒答');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)).toEqual([{ ...refusal, expected_answer: '修改后的拒答' }]);
  });

  it('修改首条引文保留元数据与后续证据，去掉失效摘要供后端重算', async () => {
    const { onChange } = await mount([annotated]);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    fill('证据引文', '新的证据');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)[0].evidence_anchors).toEqual([
      { document_id: 'doc-1', quote: '新的证据', heading_path: '指南 / 操作' }, annotated.evidence_anchors[1],
    ]);
  });

  it('只修改来源文档时保留引文原文和对应摘要', async () => {
    vi.mocked(listDocuments).mockResolvedValue([{ id: 'doc-2', filename: '另一文档' }] as Awaited<ReturnType<typeof listDocuments>>);
    const original = { ...annotated, evidence_anchors: [{ ...annotated.evidence_anchors[0], quote: ' 原始证据 ' }, annotated.evidence_anchors[1]] };
    const { onChange } = await mount([original]);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    await screen.findByRole('option', { name: '另一文档' });
    fill('证据来源文档', 'doc-2');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)[0].evidence_anchors).toEqual([{ ...original.evidence_anchors[0], document_id: 'doc-2' }, original.evidence_anchors[1]]);
  });

  it('导入的纯文本多证据保持格式且不强制补选文档', async () => {
    const imported = { ...annotated, evidence_anchors: ['原文一', '原文二'], expected_doc_id: 'doc-1' };
    const { onChange } = await mount([imported]);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    expect(screen.queryByLabelText('证据来源文档')).not.toBeInTheDocument();
    fill('证据引文', '修改原文一');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)).toEqual([{ ...imported, evidence_anchors: ['修改原文一', '原文二'] }]);
  });

  it('未修改评分规则保留旧 null，编辑旧别名时保持一致', async () => {
    const legacy = { ...annotated, scoring_rubric: null, rubric: annotated.scoring_rubric };
    const { onChange, rerender } = await mount([legacy]);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    fill('评测问题', '修改旧题目');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    expect(saved(onChange)[0].scoring_rubric).toBeNull();
    rerender(<DatasetCaseEditor token="test" kbId="kb" value={JSON.stringify([legacy])} onChange={onChange}/>);
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    fill('必要要点（required）', '新的要求');
    fireEvent.click(screen.getByRole('button', { name: '更新题目' }));
    const row = saved(onChange)[0];
    expect(row.scoring_rubric).toEqual({ ...legacy.rubric, required: ['新的要求'] });
    expect(row.rubric).toEqual(row.scoring_rubric);
  });

  it('仅填写 rubric 也标记未保存并可从会话中恢复', async () => {
    const first = await mount([], 'case-draft');
    fill('禁止内容（forbidden）', '禁止泄露密码');
    expect(first.onPendingChange).toHaveBeenLastCalledWith(true);
    first.unmount();
    const second = await mount([], 'case-draft');
    expect(screen.getByLabelText('禁止内容（forbidden）')).toHaveValue('禁止泄露密码');
    fireEvent.click(screen.getByRole('button', { name: '清空编辑' }));
    expect(second.onPendingChange).toHaveBeenLastCalledWith(false);
    expect(sessionStorage.getItem('case-draft')).toBeNull();
  });
});
