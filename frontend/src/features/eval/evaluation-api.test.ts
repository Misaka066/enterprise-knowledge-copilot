import { expect, it, vi } from 'vitest';
import { apiPost, requestJson } from '@/lib/api/transport';
import { saveDataset, submitTask } from '@/lib/api/domains/evaluation-platform';

vi.mock('@/lib/api/transport', () => ({ apiPost: vi.fn().mockResolvedValue({}), apiGet: vi.fn(), apiPut: vi.fn(), requestJson: vi.fn().mockResolvedValue({}), createIdempotencyKey: () => 'fixture-key' }));

it('实际 API 包装器透传 mixed Case、评分配置和 Task 预算用途范围', async () => {
  const dataset = { knowledge_base_id: 'kb', name: '回流混合集', kind: 'mixed' as const, draft_cases: [{ case_id: 'a', kind: 'agent' }, { case_id: 'r', kind: 'rag', turns: [{ question: '追问', expected_answer: '回答' }] }], evaluation_config: { dataset_role: 'online' as const } };
  await saveDataset('test', dataset);
  expect(apiPost).toHaveBeenCalledWith('/eval/datasets', dataset, 'test');
  const task = { dataset_version_id: 'v', snapshot_id: 's', max_cost_usd: 2, run_generation: true, budget_domain_id: 'budget', purpose: 'development' as const, case_ids: ['a', 'r'] };
  await submitTask('test', task);
  expect(requestJson).toHaveBeenCalledWith('POST', '/eval/tasks', task, { token: 'test', idempotencyKey: 'fixture-key' });
});
