"""企业生产访问边界：配置、真实 ASGI 文档及既有 Demo token。"""
import importlib
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.deps import get_auth_context
from app.api.v1.auth import login
from app.security import create_access_token
from fastapi import HTTPException
from fastapi.security import OAuth2PasswordRequestForm


def config(**extra):
    # 默认行为测试必须隔离验收进程的显式Demo开关环境。
    extra.setdefault('demo_access_enabled', None)
    return Settings(_env_file=None, jwt_secret='test-secret-that-is-at-least-32-bytes',
                    provider_credentials_encryption_key='test-only', agent_execution_encryption_key='test-only', **extra)


def test_demo_access_defaults_and_invalid_bootstrap():
    assert config(debug=True).effective_demo_access_enabled
    assert not config(debug=False).effective_demo_access_enabled
    assert config(debug=False, demo_access_enabled=True).effective_demo_access_enabled
    assert not config(debug=True, demo_access_enabled=False).effective_demo_access_enabled
    with pytest.raises(ValidationError, match='DEMO_BOOTSTRAP_ENABLED requires'):
        config(debug=False, demo_bootstrap_enabled=True)


@pytest.mark.asyncio
async def test_disabled_demo_cannot_login_or_use_existing_token():
    actor = SimpleNamespace(id=uuid.uuid4(), email='demo@example.com', is_active=True,
                            is_demo=True, token_version=0, hashed_password='unused')
    db = SimpleNamespace(scalar=AsyncMock(return_value=actor), get=AsyncMock(return_value=actor))
    token = create_access_token(str(actor.id), 0, session_id=str(uuid.uuid4()))
    with patch.object(settings, 'demo_access_enabled', False), \
         patch('app.api.v1.auth.check_login_allowed', new=AsyncMock(return_value=0)), \
         patch('app.api.v1.auth.record_login_failure', new=AsyncMock(return_value=0)), \
         patch('app.api.v1.auth.verify_password') as verify:
        with pytest.raises(HTTPException) as error:
            await login(OAuth2PasswordRequestForm(username=actor.email, password='valid-password'), db=db)
        assert error.value.status_code == 401
        verify.assert_not_called()
        with pytest.raises(HTTPException) as error:
            await get_auth_context(token=token, access_cookie=None, db=db)
        assert error.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize('debug', [False, True])
async def test_documentation_actual_asgi_routes(debug):
    import app.main as main
    # Reload registration only; ASGITransport does not execute database startup.
    with patch.object(settings, 'debug', debug):
        main = importlib.reload(main)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as client:
            for path in ('/docs', '/redoc', '/openapi.json'):
                response = await client.get(path)
                assert response.status_code == (200 if debug else 404)
            assert (await client.get('/health')).status_code == 200
    importlib.reload(main)

@pytest.mark.asyncio
async def test_disabled_demo_actual_login_and_authenticated_api():
    from fastapi import FastAPI, Depends
    from app.api.v1.auth import router
    from app.db import get_db
    actor = SimpleNamespace(id=uuid.uuid4(), email='demo@example.com', is_active=True,
                            is_demo=True, token_version=0, hashed_password='unused')
    db = SimpleNamespace(scalar=AsyncMock(return_value=actor), get=AsyncMock(return_value=actor))
    app = FastAPI()
    app.include_router(router, prefix='/auth')
    async def fake_db():
        yield db
    app.dependency_overrides[get_db] = fake_db
    @app.get('/protected')
    async def protected(context=Depends(get_auth_context)):
        return {'id': str(context.user.id)}
    token = create_access_token(str(actor.id), 0, session_id=str(uuid.uuid4()))
    with patch.object(settings, 'demo_access_enabled', False), \
         patch('app.api.v1.auth.check_login_allowed', new=AsyncMock(return_value=0)), \
         patch('app.api.v1.auth.record_login_failure', new=AsyncMock(return_value=0)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            response = await client.post('/auth/login', data={'username': actor.email, 'password':'valid-password'})
            assert response.status_code == 401
            assert 'set-cookie' not in response.headers
            assert (await client.get('/protected', headers={'Authorization': f'Bearer {token}'})).status_code == 401
            assert (await client.get('/protected', cookies={settings.auth_cookie_name: token})).status_code == 401
            actor.is_demo = False
            assert (await client.get('/protected', headers={'Authorization': f'Bearer {token}'})).status_code == 200
