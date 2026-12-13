import {render,screen,fireEvent,waitFor,act} from '@testing-library/react';
import {it,expect,vi,beforeEach,afterEach} from 'vitest';
import {listKnowledgeBases} from '@/lib/api/domains/knowledge-bases';
import {collectOnlineSamples,getDataOverview,getDataSupply,listAssets,listDataJobs,listSnapshots,repairSupplyDraft} from '@/lib/api/domains/data-platform';
import DataPage from './page';

const {session}=vi.hoisted(()=>({session:{token:'test',currentWorkspaceId:'ws',user:{role:'admin',is_demo:false}}}));
vi.mock('@/components/app-session-provider',()=>({useAppSession:()=>session}));
vi.mock('@/lib/api/domains/documents',()=>({cancelJob:vi.fn(),retryJob:vi.fn()}));
vi.mock('@/lib/api/domains/knowledge-bases',()=>({listKnowledgeBases:vi.fn()}));
vi.mock('@/lib/api/domains/data-platform',()=>({getDataOverview:vi.fn(),getDataSupply:vi.fn(),listAssets:vi.fn(),listDataJobs:vi.fn(),listSnapshots:vi.fn(),createSnapshot:vi.fn(),repairSupplyDraft:vi.fn(),collectOnlineSamples:vi.fn()}));
vi.mock('@/lib/api/domains/evaluation-platform',()=>({exportDatasetVersion:vi.fn()}));
const asset={id:'doc',filename:'制度.md',knowledge_base_id:'kb',kb_name:'制度',status:'indexed',version_no:1,quality_status:'passed',publish_status:'published',quality_score:1,applicability:{status:'effective'},governance_reasons:['quality_status:degraded'],feedback_count:0,eval_case_count:0,candidate_version_no:2,candidate_status:{quality:'degraded',publish:'pending',index:'indexed'}};
const defaultOverview={assets:{total:10,indexed:8,failed:1,processing:1,governance_todo:2,with_feedback:3,with_eval:4,candidate_pending:1},quality:{passed:7,degraded:2,failed:1,unassessed:0},applicability:{effective:8,not_yet_effective:0,expired:1,superseded:1,conflicts:1},jobs_24h:{total:5,pending:0,running:0,completed:4,cancelled:0,failed:1,success_rate:0.8},snapshots:{total:2,available:1,unavailable:1}};
beforeEach(()=>{session.currentWorkspaceId='ws';session.user.role='admin';vi.mocked(listKnowledgeBases).mockResolvedValue([{id:'kb',name:'制度',current_user_permission:'read'}] as never);vi.mocked(getDataOverview).mockResolvedValue(defaultOverview as never);vi.mocked(listDataJobs).mockResolvedValue([]);vi.mocked(listSnapshots).mockResolvedValue([]);vi.mocked(listAssets).mockResolvedValue([asset]);});
it('现行版本和候选状态正常显示并翻译治理原因',async()=>{render(<DataPage/>);expect(await screen.findByText(/现行 v1/)).toBeInTheDocument();expect(screen.getByText(/待处理 v2/)).toHaveTextContent('质量降级');expect(screen.getByText('质量降级，待复核')).toBeInTheDocument();});
it('加载期间不宣称没有文档',()=>{vi.mocked(listAssets).mockReturnValue(new Promise(()=>{}));render(<DataPage/>);expect(screen.getByRole('status',{name:'正在加载数据'})).toBeInTheDocument();expect(screen.queryByText('没有匹配的文档')).not.toBeInTheDocument();});
it('只读用户看明确权限提示，不请求历史快照或显示创建按钮',async()=>{session.user.role='user';render(<DataPage/>);await screen.findByRole('option',{name:'制度'});fireEvent.change(screen.getByLabelText('知识库'),{target:{value:'kb'}});fireEvent.click(screen.getByRole('button',{name:'知识快照'}));expect(await screen.findByText(/只有该知识库的所有者/)).toBeInTheDocument();expect(listSnapshots).not.toHaveBeenCalled();expect(screen.queryByRole('button',{name:'创建知识快照'})).not.toBeInTheDocument();});
it('工作区切换后迟到的响应不能覆盖新范围',async()=>{let finish:(value:typeof asset[])=>void=()=>{};vi.mocked(listAssets).mockReturnValueOnce(new Promise(resolve=>{finish=resolve;})).mockResolvedValueOnce([{...asset,id:'new',filename:'新范围.md'}]);const view=render(<DataPage/>);session.currentWorkspaceId='new-ws';view.rerender(<DataPage/>);await screen.findByText('新范围.md');await act(async()=>finish([asset]));expect(screen.queryByText('制度.md')).not.toBeInTheDocument();});
it('治理筛选在服务端分页，切换页签重置offset',async()=>{vi.mocked(listAssets).mockResolvedValue(Array.from({length:30},(_,i)=>({...asset,id:String(i),filename:`file-${i}`})));render(<DataPage/>);await screen.findByText('file-0');fireEvent.click(screen.getByRole('button',{name:'下一页'}));await waitFor(()=>expect(listAssets).toHaveBeenLastCalledWith('test',expect.stringContaining('offset=30'),expect.anything()));fireEvent.click(screen.getByRole('button',{name:'治理待办'}));await waitFor(()=>expect(listAssets).toHaveBeenLastCalledWith('test',expect.stringContaining('governance_only=true'),expect.anything()));expect(String(vi.mocked(listAssets).mock.calls.at(-1)?.[1])).toContain('offset=0');});

it('没有现行版本时不将缺失发布状态显示成自动发布',async()=>{vi.mocked(listAssets).mockResolvedValue([{...asset,current_version_id:null,version_no:null,quality_status:'unassessed',publish_status:null,candidate_version_no:1,candidate_status:{quality:'passed',publish:'pending',index:'indexed'}}] as never);render(<DataPage/>);await screen.findByText(/尚无服务版本/);expect(screen.queryByText(/自动发布/)).not.toBeInTheDocument();expect(screen.getByText(/待处理 v1/)).toHaveTextContent('质量通过 · 等待验收发布');});

it('展示日常运维总览、管理员观测入口，并通过服务端 facet 筛选资产',async()=>{render(<DataPage/>);expect(await screen.findByLabelText('日常运维健康总览')).toBeInTheDocument();expect(screen.getByRole('link',{name:/运维观测台/})).toHaveAttribute('href','/admin/observability');fireEvent.click(screen.getByRole('button',{name:'有反馈'}));await waitFor(()=>expect(listAssets).toHaveBeenLastCalledWith('test',expect.stringContaining('facet=feedback'),expect.anything()));});

it('快照展示不可用原因并提供带参数直达评测台的链接',async()=>{vi.mocked(listSnapshots).mockResolvedValue([{id:'snap-1',knowledge_base_id:'kb',name:'周度快照',business_date:'2026-10-01',content_hash:'abc',manifest:{versions:[{document_id:'d1'}]},status:'available',unavailable_reason:null,created_at:'2026-10-01T00:00:00Z'},{id:'snap-2',knowledge_base_id:'kb',name:'过期快照',business_date:'2026-09-01',content_hash:'def',manifest:{versions:[]},status:'unavailable',unavailable_reason:'向量模型已变更，需重建快照',created_at:'2026-09-01T00:00:00Z'}] as never);render(<DataPage/>);await screen.findByRole('option',{name:'制度'});fireEvent.change(screen.getByLabelText('知识库'),{target:{value:'kb'}});fireEvent.click(screen.getByRole('button',{name:'知识快照'}));expect(await screen.findByText(/失效原因：向量模型已变更/)).toBeInTheDocument();const links=screen.getAllByRole('link',{name:/用于评测/});expect(links[0]).toHaveAttribute('href','/eval?kb=kb&mode=platform&tab=runs&snapshot=snap-1');});

it('切换知识库时清空旧概览，局部失败可重试且不遮住资产', async () => {
  render(<DataPage/>);
  await screen.findByRole('option', {name: '制度'});
  await screen.findByRole('button', {name: '待发布版本 1'});
  vi.mocked(getDataOverview).mockRejectedValueOnce(new Error('本次概览不可用'));
  fireEvent.change(screen.getByLabelText('知识库'), {target: {value: 'kb'}});
  expect(screen.queryByRole('button', {name: '待发布版本 1'})).not.toBeInTheDocument();
  expect(screen.getByLabelText('正在加载概览')).toBeInTheDocument();
  const retry = await screen.findByRole('button', {name: '重试概览'});
  expect(screen.getByText('制度.md')).toBeVisible();
  expect(screen.queryByRole('button', {name: '待发布版本 1'})).not.toBeInTheDocument();
  vi.mocked(getDataOverview).mockResolvedValueOnce({
    ...defaultOverview, assets: {...defaultOverview.assets, candidate_pending: 3},
  } as never);
  fireEvent.click(retry);
  fireEvent.click(await screen.findByRole('button', {name: '待发布版本 3'}));
  await waitFor(() => expect(listAssets).toHaveBeenLastCalledWith(
    'test', expect.stringContaining('facet=publication'), expect.anything(),
  ));
  expect(screen.queryByRole('button', {name: '重试概览'})).not.toBeInTheDocument();
});

it('旧范围的迟到概览不得覆盖已切换的知识库', async () => {
  let finish!: (result: never) => void;
  vi.mocked(getDataOverview).mockReturnValueOnce(new Promise(resolve => {finish = resolve;}));
  render(<DataPage/>);
  await screen.findByRole('option', {name: '制度'});
  const signal = vi.mocked(getDataOverview).mock.calls.at(-1)?.[2];
  fireEvent.change(screen.getByLabelText('知识库'), {target: {value: 'kb'}});
  await screen.findByRole('button', {name: '待发布版本 1'});
  expect(signal?.aborted).toBe(true);
  await act(async () => finish({...defaultOverview, assets: {...defaultOverview.assets, candidate_pending: 99}} as never));
  expect(screen.getByRole('button', {name: '待发布版本 1'})).toBeVisible();
  expect(screen.queryByRole('button', {name: '待发布版本 99'})).not.toBeInTheDocument();
});

it('适用期提醒清空旧搜索并在第一页按非现行范围筛选，不混入候选版本', async () => {
  vi.mocked(getDataOverview).mockResolvedValueOnce({
    ...defaultOverview, snapshots: null,
    applicability: {...defaultOverview.applicability, expired: 1, superseded: 0},
  });
  vi.mocked(listAssets).mockResolvedValue(Array.from({length: 30}, (_, i) => ({
    ...asset, id: String(i), filename: `file-${i}`,
  })));
  render(<DataPage/>);
  await screen.findByText('file-0');
  const search = screen.getByLabelText('搜索文档');
  fireEvent.change(search, {target: {value: '无关词'}});
  await waitFor(() => expect(vi.mocked(listAssets).mock.calls.length).toBe(2));
  fireEvent.click(await screen.findByRole('button', {name: '下一页'}));
  await waitFor(() => expect(vi.mocked(listAssets).mock.calls.length).toBe(3));
  vi.mocked(listAssets).mockResolvedValueOnce([{
    ...asset, filename: '失效制度.md', candidate_version_no: null, candidate_status: null,
    applicability: {status: 'expired'}, governance_reasons: [],
  }]);
  fireEvent.click(screen.getByRole('button', {name: /适用期与失效提醒 1 篇非现行/}));
  await screen.findByText('失效制度.md');
  const params = new URLSearchParams(vi.mocked(listAssets).mock.calls.at(-1)?.[1]);
  expect(params.get('facet')).toBe('non_applicable');
  expect(params.get('offset')).toBe('0');
  expect(params.has('q')).toBe(false);
  expect(params.has('governance_only')).toBe(false);
  expect(search).toHaveValue('');
  expect(screen.getByRole('button', {name: '非现行'})).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByText('已失效')).toBeVisible();
});

const runningJob = {
  id: 'job', kb_id: 'kb', kb_name: '制度', filename: '摄入中.md', status: 'running',
  progress: 20, error: null, retryable: false, document_id: 'doc',
};

afterEach(() => {vi.useRealTimers();});

async function openJobs() {
  vi.useFakeTimers();
  vi.mocked(listDataJobs).mockResolvedValue([runningJob]);
  await act(async () => {render(<DataPage/>);});
  await act(async () => {fireEvent.click(screen.getByRole('button', {name: '摄入任务'}));});
  expect(screen.getByText('摄入中.md')).toBeVisible();
}

async function advance(ms: number) {
  await act(async () => {await vi.advanceTimersByTimeAsync(ms);});
}

it('慢轮询不被定时中止，完成后满五秒才开始下一轮，终态停轮询', async () => {
  await openJobs();
  let finish!: (rows: typeof runningJob[]) => void;
  vi.mocked(listDataJobs).mockReturnValueOnce(new Promise(resolve => {finish = resolve;}));
  await advance(5000);
  const signal = vi.mocked(listDataJobs).mock.calls[1][2];
  await advance(12000);
  expect(signal?.aborted).toBe(false);
  expect(listDataJobs).toHaveBeenCalledTimes(2);
  expect(screen.getByText('摄入中.md')).toBeVisible();
  expect(screen.queryByLabelText('正在加载数据')).toBeNull();
  await act(async () => finish([{...runningJob, progress: 80}]));
  expect(screen.getByText('制度 · 80%')).toBeVisible();
  vi.mocked(listDataJobs).mockResolvedValueOnce([{...runningJob, status: 'completed', progress: 100}]);
  await advance(4999);
  expect(listDataJobs).toHaveBeenCalledTimes(2);
  await advance(1);
  expect(screen.getByText('制度 · 100%')).toBeVisible();
  await advance(15000);
  expect(listDataJobs).toHaveBeenCalledTimes(3);
});

it.each(['刷新', '取消任务'])('轮询失败保留任务，但点击“%s”触发的刷新失败必须可见', async (button) => {
  await openJobs();
  vi.mocked(listDataJobs).mockRejectedValueOnce(new Error('静默失败'));
  await advance(5000);
  expect(screen.getByText('摄入中.md')).toBeVisible();
  expect(screen.queryByText('静默失败')).toBeNull();
  await advance(5000);
  expect(listDataJobs).toHaveBeenCalledTimes(3);
  vi.mocked(listDataJobs).mockRejectedValueOnce(new Error('主动刷新失败'));
  await act(async () => {fireEvent.click(screen.getByRole('button', {name: button}));});
  expect(screen.getByText('主动刷新失败')).toBeVisible();
  expect(screen.getByRole('button', {name: '刷新'})).toBeEnabled();
});

it('切换知识库后不接收旧轮询结果，也不在旧范围继续调度', async () => {
  await openJobs();
  let finish!: (rows: typeof runningJob[]) => void;
  vi.mocked(listDataJobs).mockReturnValueOnce(new Promise(resolve => {finish = resolve;}))
    .mockResolvedValueOnce([{...runningJob, status: 'completed', filename: '新库任务.md'}]);
  await advance(5000);
  const signal = vi.mocked(listDataJobs).mock.calls[1][2];
  await act(async () => {fireEvent.change(screen.getByLabelText('知识库'), {target: {value: 'kb'}});});
  expect(signal?.aborted).toBe(true);
  await act(async () => finish([runningJob]));
  await advance(10000);
  expect(screen.getByText('新库任务.md')).toBeVisible();
  expect(listDataJobs).toHaveBeenCalledTimes(3);
});

it('慢概览不被轮询中止，也不阻塞任务进度，多次请求合并为一次补刷', async () => {
  await openJobs();
  let finish!: (data: typeof defaultOverview) => void;
  vi.mocked(getDataOverview).mockReturnValueOnce(new Promise(resolve => {finish = resolve;}));
  await advance(15000);
  expect(listDataJobs).toHaveBeenCalledTimes(4);
  expect(getDataOverview).toHaveBeenCalledTimes(2);
  expect(vi.mocked(getDataOverview).mock.calls[1][2]?.aborted).toBe(false);
  await act(async () => finish(defaultOverview));
  expect(getDataOverview).toHaveBeenCalledTimes(3);
});

it('数据供给视图对普通只读成员屏蔽线上样本，对授权管理者展示双下游供给与失效草稿清理', async () => {
  session.user.role = 'user';
  const view = render(<DataPage/>);
  await screen.findByRole('option', {name: '制度'});
  fireEvent.change(screen.getByLabelText('知识库'), {target: {value: 'kb'}});
  fireEvent.click(screen.getByRole('button', {name: '数据供给'}));
  expect(await screen.findByText(/派生线上样本与数据供给受工作区运营权限保护/)).toBeInTheDocument();
  expect(getDataSupply).not.toHaveBeenCalled();
  view.unmount();

  session.user.role = 'admin';
  const supplyFixture = {
    knowledge_base_id: 'kb',
    knowledge_base_name: '制度',
    retrieval_supply: {
      served_documents: 8,
      business_date: '2026-11-20',
      embedding_identity: {embedding_provider: 'dashscope', embedding_model: 'qwen-embed', embedding_dim: 1536},
      snapshots: {
        total: 2,
        available: 1,
        unavailable: 1,
        latest: {id: 'snap-1', name: '基线快照', business_date: '2026-11-20', content_hash: 'abc1234567', version_count: 8, status: 'available', unavailable_reason: null, created_at: '2026-11-20T00:00:00Z'},
      },
    },
    evaluation_supply: {
      sampling: {enabled: true, target_size: 100, dataset_id: 'ds-online', last_collected_at: null, next_refresh_at: null, rotation_status: 'blocked', rotation_required: 25, rotation_available: 12, rotation_clean_available: 10, shortage: 13, blocked_error: 'source_or_policy_unavailable'},
      sample_pool: {visible_pending: 5, visible_annotated: 42, revoked_or_unavailable: 2, pending_by_kind: {rag: 3, agent: 2}, annotated_by_kind: {rag: 26, agent: 16}, annotated_by_source: {message: 30, feedback: 12}, unused_annotated: 12, unused_acceptance_eligible: 10},
      online_draft_preflight: {dataset_id: 'ds-online', dataset_name: '线上回流', total_draft_cases: 43, valid_cases: 42, revoked_or_invalid_cases: 1, rag_cases: 26, agent_cases: 16, development_conflict_count: 1, development_conflict_case_ids: ['sample:1'], core_overlap_count: 0, acceptance_ready: false, blocking_reasons: ['revoked_sources_in_draft', 'total_below_100', 'agent_below_20', 'development_leakage']},
      published_packages: [{dataset_id: 'ds-core', dataset_name: 'Agent核心v2', version_id: 'ver-2', version_no: 2, dataset_role: 'core', kind: 'agent', dataset_hash: 'deadbeef123456', contract_version: 'evaluation-quality/v1', requires_snapshot: true, snapshot_id: 'snap-1', snapshot_status: 'available', case_count: 24, rag_count: 0, agent_count: 24, development_conflict_count: 0, task_count: 3, completed_task_count: 2, open_issue_count: 1, created_at: '2026-11-20T00:00:00Z'}],
    },
  };
  vi.mocked(getDataSupply).mockResolvedValue(supplyFixture as never);
  vi.mocked(repairSupplyDraft).mockResolvedValue({knowledge_base_id: 'kb', dataset_id: 'ds-online', retained_cases: 42, evicted_cases: 1, rotation_status: 'draft_repaired'});
  vi.mocked(collectOnlineSamples).mockResolvedValue({collected: 2});

  render(<DataPage/>);
  await screen.findByRole('option', {name: '制度'});
  fireEvent.change(screen.getByLabelText('知识库'), {target: {value: 'kb'}});
  fireEvent.click(screen.getByRole('button', {name: '数据供给'}));
  expect(await screen.findByLabelText('双下游数据供给闭环')).toBeInTheDocument();
  expect(screen.getByText(/最新快照：基线快照/)).toBeInTheDocument();
  expect(screen.getByText(/Agent核心v2 · v2/)).toBeInTheDocument();
  expect(screen.getByText(/草稿包含已撤权或失效来源/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', {name: '清理失效草稿来源'}));
  await waitFor(() => expect(repairSupplyDraft).toHaveBeenCalledWith('test', 'kb'));
  expect(await screen.findByText(/已剔除 1 条失效来源草稿/)).toBeInTheDocument();

  vi.mocked(repairSupplyDraft).mockRejectedValueOnce(new Error('服务暂不可用'));
  fireEvent.click(await screen.findByRole('button', {name: '清理失效草稿来源'}));
  expect(await screen.findByText('服务暂不可用')).toBeInTheDocument();
  expect(screen.getByLabelText('双下游数据供给闭环')).toBeInTheDocument();
});
