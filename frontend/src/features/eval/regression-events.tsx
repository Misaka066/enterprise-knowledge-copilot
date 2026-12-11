"use client";

import { useEffect, useState } from 'react';
import { getEvents, type EvaluationEvent } from '@/lib/api/domains/evaluation-platform';
import { Alert } from '@/components/ui/alert';
import { failureText } from './platform-panel';

const eventTypeLabels: Record<string, string> = {
  knowledge: '知识变化',
  knowledge_published: '知识发布更新',
  configuration: '模型与检索配置变更',
  deployment: '应用部署变更',
};

export function RegressionEvents({ token, kbId }: { token: string; kbId: string }) {
  const [events, setEvents] = useState<EvaluationEvent[]>([]);
  const [error, setError] = useState('');

  useEffect(() => {
    const c = new AbortController();
    async function load() {
      try {
        const rows = await getEvents(token, kbId, c.signal);
        if (!c.signal.aborted) {
          setEvents(rows);
          setError('');
        }
      } catch (e) {
        if (!c.signal.aborted) setError(e instanceof Error ? e.message : String(e));
      }
    }
    void load();
    const timer = setInterval(() => void load(), 15000);
    return () => {
      c.abort();
      clearInterval(timer);
    };
  }, [token, kbId]);

  return (
    <section className="space-y-3">
      <h3 className="font-medium">触发记录与派发失败</h3>
      {error && <Alert variant="error">{error}</Alert>}
      {events.length === 0 && !error && <p className="text-sm text-slate-600">尚无触发记录。</p>}
      <ol className="divide-y">
        {events.map((e) => (
          <li key={e.id} className="space-y-1 py-3">
            <p className="text-sm">
              {eventTypeLabels[e.event_type] ?? e.event_type} ·{' '}
              {e.status === 'pending' ? '待派发' : e.status === 'failed' ? '派发失败' : '已派发'}
            </p>
            <p className="text-xs text-slate-500">{new Date(e.created_at).toLocaleString('zh-CN')}</p>
            {Object.entries(e.dispatch_errors).map(([policy, code]) => (
              <p key={policy} className="break-all text-sm text-red-700">
                规则 {policy.slice(0, 8)}：{failureText(code)}
              </p>
            ))}
          </li>
        ))}
      </ol>
    </section>
  );
}
