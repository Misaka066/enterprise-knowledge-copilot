"""Provider 逐调用性能与用户/评审耗时分别汇总，缺测不补零。"""
from dataclasses import asdict
from app.observability.execution_meter import ExecutionMeter, InvocationRecord


def summarize_performance(results):
    records, seen = [], set()
    def visit(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key == 'invocations' and isinstance(item, list):
                    for record in item:
                        identifier = record.get('model_call_id')
                        if identifier and identifier in seen:
                            continue
                        if identifier:
                            seen.add(identifier)
                        records.append(InvocationRecord(**record))
                elif key not in {'replay_input', 'judge_invocations'}:
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit(results)
    by_purpose = {}
    fields = ('provider_ttft_ms', 'provider_tpot_ms', 'provider_output_span_ms', 'provider_token_out',
              'provider_ttft_reason', 'provider_tpot_reason', 'provider_timing_basis', 'usage_source')
    for purpose in dict.fromkeys(r.purpose for r in records if r.capability == 'llm'):
        summary = asdict(ExecutionMeter(call_limit=max(1, len(records)),
            records=[r for r in records if r.purpose == purpose]).summary())
        by_purpose[purpose] = {key: summary[key] for key in fields}
    generation = [r for r in records if r.purpose in {'chat', 'generation', 'regenerate'}]
    summary = ExecutionMeter(call_limit=max(1, len(generation)), records=generation).summary()
    metrics = {key: getattr(summary, key) for key in ('provider_ttft_ms', 'provider_tpot_ms')}
    return {'metrics': metrics, 'provider_by_purpose': by_purpose,
            'status': 'measured' if summary.provider_ttft_ms is not None and summary.provider_tpot_ms is not None
                      else 'incomplete', 'basis': 'client_observed_stream',
            'ttft_reason': summary.provider_ttft_reason, 'tpot_reason': summary.provider_tpot_reason}
