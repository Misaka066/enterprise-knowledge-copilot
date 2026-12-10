"""导出实际装配路由、依赖和源位置，供人工核查用途及授权链。"""
import inspect
import json
from pathlib import Path
from fastapi.routing import APIRoute
from app.main import app

ROOT = Path(__file__).resolve().parents[2]


def inventory():
    rows = []
    routes = []
    for entry in app.routes:
        if isinstance(entry, APIRoute):
            routes.append(entry)
        elif hasattr(entry, "effective_route_contexts"):
            routes.extend(entry.effective_route_contexts())
    for route in routes:
        endpoint = inspect.unwrap(route.endpoint)
        dependencies = set()

        def collect(dependant):
            if dependant.call:
                dependencies.add(getattr(dependant.call, '__name__', type(dependant.call).__name__))
            for child in dependant.dependencies:
                collect(child)

        collect(route.dependant)
        module = endpoint.__module__.split('.')[-1]
        category = '运维' if module in {'operations', 'audit'} or route.path in {'/health', '/ready', '/metrics'} else '受控诊断' if module == 'retrieval_debug' else '业务'
        source = inspect.getsource(endpoint)
        checks = [name for name in ('check', 'get_checked', 'require_kb_permission', 'require_kb_ai_consume', 'ensure_demo_capability', 'require_workspace_role') if name + '(' in source]
        for method in sorted(route.methods):
            rows.append({'method': method, 'path': route.path, 'category': category, 'decision': '保留',
                         'source': f'{Path(inspect.getsourcefile(endpoint)).relative_to(ROOT)}:{inspect.getsourcelines(endpoint)[1]}',
                         'auth_dependencies': sorted(dependencies - {endpoint.__name__}), 'inline_scope_checks': checks,
                         'handler': endpoint.__name__, 'module': module,
                         'caller': ('公开登录/健康探针' if route.path in {'/api/v1/auth/login','/health','/ready'} else '内网Prometheus' if route.path == '/metrics' else '管理员控制台/运维脚本' if category == '运维' else '调试控制台' if category == '受控诊断' else '前端领域API、评测worker或兼容CLI'),
                         'resource_scope': ('平台管理员' if 'require_admin' in dependencies else '工作区/知识库/会话资源范围；见source下游调用' if '/auth/' not in route.path and route.path.startswith('/api/') else '当前身份或公开认证/探针'),
                         'model_cost': ('所属模块具备模型调用能力；具体入口见source，费用经ProviderGateway' if module in {'assistant','chat','agent_runs','eval','evaluation_platform','retrieval_debug','documents','ingest_jobs','provider_connections','settings','memories'} else '入口无直接模型调用'),
                         'side_effect': ('只读；ready含可回收存储探针' if route.path == '/ready' else '只读' if method in {'GET','HEAD','OPTIONS'} else '包含审批后工单写入或对账' if module in {'assistant','agent_runs','operations'} else '业务状态写入/异步派发，按source核查' if method not in {'GET','HEAD','OPTIONS'} else '只读；ready含可回收存储探针' if route.path == '/ready' else '只读')})
    return sorted(rows, key=lambda row: (row['path'], row['method']))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(inventory(), ensure_ascii=False, indent=2) + '\n')
