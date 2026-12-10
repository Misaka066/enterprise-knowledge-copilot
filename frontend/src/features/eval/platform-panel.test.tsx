import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe,it,expect,vi,beforeEach } from 'vitest';
import { getDatasets,getTasks,getPolicies,getVersions,getEvents,getBudgetDomains } from '@/lib/api/domains/evaluation-platform';
import { listSnapshots } from '@/lib/api/domains/data-platform';
import { listDocuments } from '@/lib/api/domains/documents';
import { UnsavedChangesProvider } from '@/components/unsaved-changes-provider';
import { PlatformPanel,displayValue,failureText } from './platform-panel';
vi.mock('@/lib/api/domains/documents', () => ({listDocuments: vi.fn().mockResolvedValue([])}));
vi.mock('@/lib/api/domains/data-platform',()=>({listSnapshots:vi.fn().mockResolvedValue([])}));
vi.mock('@/lib/api/transport',()=>({apiGet:vi.fn().mockResolvedValue([]),apiPost:vi.fn(),requestJson:vi.fn()}));
vi.mock('@/lib/api/domains/evaluation-platform',()=>({getDatasets:vi.fn().mockResolvedValue([]),getTasks:vi.fn().mockResolvedValue([]),getPolicies:vi.fn().mockResolvedValue([]),getVersions:vi.fn().mockResolvedValue([]),getEvents:vi.fn().mockResolvedValue([]),getBudgetDomains:vi.fn().mockResolvedValue([]),saveDataset:vi.fn(),publishDataset:vi.fn(),submitTask:vi.fn(),cancelTask:vi.fn(),savePolicy:vi.fn(),getReport:vi.fn(),reviewTask:vi.fn(),importCIReport:vi.fn(),exportDatasetVersion:vi.fn()}));
beforeEach(() => { vi.mocked(getEvents).mockResolvedValue([]); vi.mocked(getVersions).mockResolvedValue([]); vi.mocked(listDocuments).mockResolvedValue([]); vi.mocked(getBudgetDomains).mockResolvedValue([]); });
describe('评测中台',()=>{
 beforeEach(()=>{sessionStorage.clear();vi.mocked(listDocuments).mockResolvedValue([]);for(const fn of [getDatasets,getTasks,getPolicies,listSnapshots])vi.mocked(fn).mockResolvedValue([]);});
 it('缺失指标显示未知',()=>{expect(displayValue(null)).toBe('未知');expect(displayValue(0)).toBe('0');expect(failureText('eval_judge_not_configured')).toBe('请先配置独立 Judge，再开启生成与 Judge 评分。');});
 it('缺少知识库时提示选择，不提交任务',()=>{render(<UnsavedChangesProvider><PlatformPanel token="test" kbId=""/></UnsavedChangesProvider>);expect(screen.getByText('请先选择知识库。')).toBeInTheDocument();});
 it('后台运行需要已发布版本和显式预算',async()=>{render(<UnsavedChangesProvider><PlatformPanel token="test" kbId="kb"/></UnsavedChangesProvider>);fireEvent.click(screen.getByRole('button',{name:'运行记录'}));await waitFor(()=>expect(screen.getByRole('button',{name:'提交后台评测'})).toBeDisabled());expect(screen.getAllByLabelText('单次预算（USD）')[0]).toHaveValue(null);});
 it('挂载工作台六个子页，知识库切换清空旧输入', async () => {
  const view = render(<UnsavedChangesProvider><PlatformPanel token="test" kbId="kb"/></UnsavedChangesProvider>);
  fireEvent.click(screen.getByRole('button', { name: '工作台' }));
  expect(await screen.findByRole('navigation', { name: '工作台功能' })).toBeVisible();
  expect(screen.getByRole('button', { name: '问题闭环' })).toBeVisible();
  fireEvent.change(screen.getByLabelText('实验名称'), { target: { value: '旧知识库实验' } });
  view.rerender(<UnsavedChangesProvider><PlatformPanel token="test" kbId="kb-2"/></UnsavedChangesProvider>);
  fireEvent.click(screen.getByRole('button', { name: '工作台' }));
  expect(await screen.findByLabelText('实验名称')).toHaveValue('');
 });
});

describe('数据集编辑安全', () => {
 const rows = [
  { id: 'a', name: '题集 A', kind: 'rag' as const, knowledge_base_id: 'kb', draft_cases: [{ case_id: 'a1', question: 'A 的问题', question_type: 'refusal' }] },
  { id: 'b', name: '题集 B', kind: 'rag' as const, knowledge_base_id: 'kb', draft_cases: [{ case_id: 'b1', question: 'B 的问题', question_type: 'refusal' }] },
 ];
 beforeEach(() => {
  vi.clearAllMocks(); sessionStorage.clear(); vi.mocked(listDocuments).mockResolvedValue([]); vi.mocked(getVersions).mockResolvedValue([]);
  vi.mocked(getDatasets).mockResolvedValue(rows); vi.mocked(getTasks).mockResolvedValue([]); vi.mocked(getPolicies).mockResolvedValue([]); vi.mocked(listSnapshots).mockResolvedValue([]);
 });
 function mount() { return render(<UnsavedChangesProvider><PlatformPanel token="test" kbId="kb"/></UnsavedChangesProvider>); }
 it('运行页选择 B 不会改变编辑页 A 的身份和题目', async () => {
  const { saveDataset } = await import('@/lib/api/domains/evaluation-platform');
  vi.mocked(saveDataset).mockResolvedValue(rows[0]);
  mount(); await screen.findByLabelText('编辑草稿');
  fireEvent.change(screen.getByLabelText('编辑草稿'), { target: { value: 'a' } });
  fireEvent.click(screen.getByRole('button', { name: '运行记录' }));
  fireEvent.change(screen.getAllByLabelText('数据集')[0], { target: { value: 'b' } });
  fireEvent.click(screen.getByRole('button', { name: '数据集' }));
  expect(screen.getByLabelText('数据集名称')).toHaveValue('题集 A');
  expect(screen.getByText('1. A 的问题')).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: '保存草稿' }));
  await waitFor(() => expect(saveDataset).toHaveBeenCalledWith('test', expect.objectContaining({ name: '题集 A', draft_cases: rows[0].draft_cases }), 'a'));
 });
 it('未保存字段或未加入的问题阻止发布', async () => {
  const { getVersions } = await import('@/lib/api/domains/evaluation-platform');
  vi.mocked(getVersions).mockResolvedValue([]);
  vi.mocked(listSnapshots).mockResolvedValue([{ id: 'snapshot', name: '快照', business_date: '2026-11-04' }] as Awaited<ReturnType<typeof listSnapshots>>);
  mount(); await screen.findByLabelText('编辑草稿');
  fireEvent.change(screen.getByLabelText('编辑草稿'), { target: { value: 'a' } });
  fireEvent.change(screen.getByLabelText('默认知识快照'), { target: { value: 'snapshot' } });
  expect(screen.getByRole('button', { name: '发布版本' })).toBeEnabled();
  fireEvent.change(screen.getByLabelText('数据集名称'), { target: { value: '未保存名称' } });
  expect(screen.getByRole('button', { name: '发布版本' })).toBeDisabled();
  fireEvent.change(screen.getByLabelText('数据集名称'), { target: { value: '题集 A' } });
  fireEvent.change(screen.getByLabelText('评测问题'), { target: { value: '尚未加入的问题' } });
  expect(screen.getByRole('button', { name: '保存草稿' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '发布版本' })).toBeDisabled();
 });
 it('非法导入保留已有草稿并显示错误，不崩溃', async () => {
  mount(); await screen.findByLabelText('编辑草稿');
  fireEvent.change(screen.getByLabelText('编辑草稿'), { target: { value: 'a' } });
  const file = new File(['[null]'], 'invalid.json', { type: 'application/json' });
  Object.defineProperty(file, 'text', { value: async () => '[null]' });
  fireEvent.change(screen.getByLabelText('导入题集 JSON'), { target: { files: [file] } });
  await screen.findByText('题目必须是 JSON 对象数组；每一项都需要是题目对象。');
  expect(screen.getByText('1. A 的问题')).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('题目与标注（JSON 数组）'), { target: { value: '[null]' } });
  expect(screen.getByText(/请在高级编辑中修正/)).toBeInTheDocument();
 });
 it('离开并回来可恢复未保存名称和问题输入', async () => {
  const first = mount(); await screen.findByLabelText('编辑草稿');
  fireEvent.change(screen.getByLabelText('数据集名称'), { target: { value: '会话内草稿' } });
  fireEvent.change(screen.getByLabelText('评测问题'), { target: { value: '未加入问题' } });
  first.unmount(); mount(); await screen.findByLabelText('编辑草稿');
  expect(screen.getByLabelText('数据集名称')).toHaveValue('会话内草稿');
  expect(screen.getByLabelText('评测问题')).toHaveValue('未加入问题');
  expect(screen.getByRole('button', { name: '保存草稿' })).toBeDisabled();
 });
 it('保存进行中锁定所有草稿编辑，避免旧响应覆盖新输入', async () => {
  const { saveDataset } = await import('@/lib/api/domains/evaluation-platform');
  let resolve!: (row: typeof rows[number]) => void;
  vi.mocked(saveDataset).mockImplementation(() => new Promise(done => { resolve = done; }));
  mount(); await screen.findByLabelText('编辑草稿');
  fireEvent.change(screen.getByLabelText('编辑草稿'), { target: { value: 'a' } });
  fireEvent.click(screen.getByRole('button', {name:'保存草稿'}));
  expect(screen.getByLabelText('数据集名称')).toBeDisabled();
  expect(screen.getByLabelText('评测问题')).toBeDisabled();
  expect(screen.getByLabelText('题目与标注（JSON 数组）')).toBeDisabled();
  resolve(rows[0]);
  await waitFor(() => expect(screen.getByLabelText('数据集名称')).toBeEnabled());
 });
 it('只读浏览不恢复拥有者的非法会话草稿', async () => {
  sessionStorage.setItem('eval-draft:kb:question:new', 'pending-question');
  sessionStorage.setItem('eval-draft:kb', JSON.stringify({id:'a',name:'私有未保存草稿',kind:'rag',value:'[null]',saved:'old'}));
  render(<UnsavedChangesProvider><PlatformPanel token="test" kbId="kb" canManage={false}/></UnsavedChangesProvider>);
  await screen.findByLabelText('查看数据集');
  fireEvent.click(screen.getByRole('button', {name:'数据集'}));
  expect(screen.getByLabelText('查看数据集')).toHaveValue('');
  fireEvent.change(screen.getByLabelText('查看数据集'), {target:{value:'a'}});
  expect(screen.getByText('1 条草稿题目')).toBeVisible();
  expect(JSON.parse(sessionStorage.getItem('eval-draft:kb')!).name).toBe('私有未保存草稿');
  expect(sessionStorage.getItem('eval-draft:kb:question:new')).toBe('pending-question');
 });
 it('只读用户可以浏览数据集版本', async () => {
  render(<UnsavedChangesProvider><PlatformPanel token="test" kbId="kb" canManage={false}/></UnsavedChangesProvider>);
  await screen.findByLabelText('查看数据集');
  fireEvent.click(screen.getByRole('button', { name: '数据集' }));
  fireEvent.change(screen.getByLabelText('查看数据集'), { target: { value: 'a' } });
  expect(screen.getByText('1 条草稿题目')).toBeVisible();
  expect(screen.queryByRole('button', { name: '保存草稿' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '自动回归' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '工作台' })).not.toBeInTheDocument();
 });
});
