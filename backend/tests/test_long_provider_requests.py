"""长等待离线调用复用SSE，完整性、usage和取消均在本地验证。"""
import asyncio
import json
from unittest.mock import patch

import httpx
import pytest

from app.providers.openai_compatible import OpenAICompatibleLLM
from app.providers.base import ProviderInvalidResponseError


def llm(**kwargs):
    return OpenAICompatibleLLM('https://fixture.invalid/v1','test','grok-4.7',
        stream_generate=True,timeout_seconds=600,enforce_exact_model_identity=True,**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize('json_fallback', [False,True])
async def test_streamed_generate_keeps_usage_finish_identity_and_long_timeout(json_fallback):
    calls=[]
    body={'id':'fixture','model':'grok-4.7','choices':[{'message':{'content':'{"ok":true}'},'finish_reason':'length'}],
          'usage':{'prompt_tokens':221,'completion_tokens':1,'total_tokens':590,'prompt_tokens_details':{'cached_tokens':192}}}
    def handler(request):
        calls.append(request)
        if json_fallback:
            return httpx.Response(200,json=body)
        events=[{'id':'fixture','model':'grok-4.7','choices':[{'delta':{'content':'{"ok":true}'},'finish_reason':'length'}]},
                {'model':'grok-4.7','choices':[],'usage':body['usage']}]
        return httpx.Response(200,text=''.join('data: '+json.dumps(e)+'\n\n' for e in events)+'data: [DONE]\n\n',headers={'content-type':'text/event-stream'})
    original=httpx.AsyncClient
    with patch('app.providers.openai_compatible.httpx.AsyncClient',lambda **kw:original(transport=httpx.MockTransport(handler),**kw)):
        result=await llm().generate([])
    assert result.content=='{"ok":true}' and result.token_in==221 and result.token_out==369
    assert result.cache_read_tokens==192 and result.raw['choices'][0]['finish_reason']=='length'
    assert result.raw['model']=='grok-4.7' and result.raw['id']=='fixture'
    assert json.loads(calls[0].content)['stream'] is True
    assert calls[0].extensions['timeout']['read']==600


@pytest.mark.asyncio
async def test_generate_rejects_incomplete_sse():
    original=httpx.AsyncClient
    event={'model':'grok-4.7','choices':[{'delta':{'content':'{}'},'finish_reason':'stop'}]}
    with patch('app.providers.openai_compatible.httpx.AsyncClient',lambda **kw:original(transport=httpx.MockTransport(lambda r:httpx.Response(200,text='data: '+json.dumps(event)+'\n\n')),**kw)):
        with pytest.raises(ProviderInvalidResponseError,match='incomplete_stream'):
            await llm().generate([])


@pytest.mark.asyncio
async def test_generate_timeout_and_cancel_close_stream():
    closed=[]
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(1)
            yield b'data: [DONE]\n\n'
        async def aclose(self):closed.append(True)
    original=httpx.AsyncClient
    with patch('app.providers.openai_compatible.httpx.AsyncClient',lambda **kw:original(transport=httpx.MockTransport(lambda r:httpx.Response(200,stream=Slow())),**kw)):
        provider=llm()
        provider.timeout_seconds=.01
        with pytest.raises(TimeoutError):
            await provider.generate([])
        provider.timeout_seconds=600
        task=asyncio.create_task(provider.generate([]))
        await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(closed)==2


@pytest.mark.asyncio
@pytest.mark.parametrize('body', ['data: [DONE]\n\n', 'data: invalid\n\ndata: [DONE]\n\n',
    'data: {"model":"grok-4.7","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":1}}\n\ndata: [DONE]\n\n'])
async def test_generate_requires_real_model_response_not_only_done(body):
    original=httpx.AsyncClient
    with patch('app.providers.openai_compatible.httpx.AsyncClient',lambda **kw:original(transport=httpx.MockTransport(lambda r:httpx.Response(200,text=body)),**kw)):
        with pytest.raises(ProviderInvalidResponseError,match='missing_choices'):
            await llm().generate([])
