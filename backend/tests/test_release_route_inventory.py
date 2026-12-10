"""清单必须包含FastAPI懒装配的业务路由，不能只导出根探针。"""
from scripts.route_inventory import inventory


def test_inventory_includes_nested_api_routes_and_auth_evidence():
    rows = {(row['method'], row['path']): row for row in inventory()}
    assert ('POST', '/api/v1/auth/login') in rows
    assert ('GET', '/api/v1/data/assets') in rows
    assert ('GET', '/api/v1/eval/datasets') in rows
    assert ('GET', '/metrics') in rows
    protected = rows['GET', '/api/v1/admin/runtime-health']
    assert 'require_admin' in protected['auth_dependencies']
    assert protected['side_effect'] == '只读'
