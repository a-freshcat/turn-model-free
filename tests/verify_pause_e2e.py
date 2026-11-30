"""Run the real gateway over TCP against fixture-only upstreams."""

import asyncio
import json
import secrets
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import app
from upstream_client import DONE, encode_event


class FixturePlugin:
    def __init__(self):
        self.codearts_calls = 0

    async def chat(self, payload, *, stream):
        if payload['model'].startswith('buddy/'):
            return httpx.Response(200, json={'choices': [{'message': {'content': 'fixture'}}]})
        self.codearts_calls += 1
        busy = self.codearts_calls <= 4
        detail = 'error_code=TM.00000001; reason=busy' if busy else 'reason=permission'
        error = {'error': {'message': f'codearts: model request failed with HTTP 403 ({detail})',
                           'status': 403}}
        if busy and stream:
            return httpx.Response(200, content=encode_event(error) + DONE,
                                  headers={'Content-Type': 'text/event-stream'})
        return httpx.Response(403, json=error)


async def verify():
    key = secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory() as directory, socket.socket() as listener:
        accounts = Path(directory) / 'accounts.json'
        accounts.write_text(json.dumps({'accounts': [
            {'id': channel, 'channel': channel, 'driver': 'demo', 'jitter_ms': 0,
             'models': {f'{channel}/fixture': 'fixture'}}
            for channel in ('gemini_api', 'antigravity')]}), encoding='utf-8')
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        base = f'http://127.0.0.1:{listener.getsockname()[1]}'
        with patch.dict('os.environ', {'GATEWAY_API_KEY': key, 'GATEWAY_ACCOUNTS': str(accounts)}):
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False))
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        if task.done():
                            await task
                            raise RuntimeError('Gateway stopped while starting')
                        await asyncio.sleep(.02)
                plugin = FixturePlugin()
                app.state.web.plugin = plugin
                async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=10,
                        headers={'Authorization': f'Bearer {key}'}) as client:
                    async def chat(model='codearts/fixture', stream=False):
                        return await client.post('/v1/chat/completions', json={'model': model,
                            'stream': stream, 'messages': [{'role': 'user', 'content': 'fixture'}]})

                    async def state():
                        response = await client.get('/ui/protection')
                        response.raise_for_status()
                        return response.json()

                    for _ in range(3):
                        response = await chat()
                        assert response.status_code == 503
                        detail = response.json()['error']
                        assert detail['code'] == 'upstream_transient' and detail['upstream_detail'] == 'TM.00000001'
                    streamed = await chat(stream=True)
                    assert streamed.status_code == 200
                    frame = json.loads(streamed.content.splitlines()[0].removeprefix(b'data: '))
                    assert frame['error']['code'] == 'upstream_transient' and streamed.content.endswith(DONE)
                    snapshot = await state()
                    assert not snapshot['paused'] and not snapshot['codearts_paused']
                    assert snapshot['recent_network_failure_count'] == 4
                    print('CodeArts busy 403: HTTP 503 + terminal SSE; four occurrences do not pause dispatch')

                    for index in range(3):
                        response = await chat()
                        assert response.status_code == 403
                        assert response.json()['error']['code'] == 'upstream_forbidden'
                        snapshot = await state()
                        assert not snapshot['paused'] and snapshot['codearts_paused'] == (index == 2)
                    blocked = await chat()
                    assert blocked.json()['error']['code'] == 'codearts_paused' and plugin.codearts_calls == 7
                    print('Third CodeArts permission 403 blocks CodeArts only; next request never reaches upstream')

                    for model in ('buddy/fixture', 'gemini_api/fixture', 'antigravity/fixture'):
                        response = await chat(model)
                        assert response.status_code == 200 and response.json()['choices']
                        print(f'{model}: HTTP 200 while CodeArts is paused')
                    response = await client.post('/ui/protection', json={
                        'method': 'protection.resume', 'payload': {'acknowledge': True}})
                    assert response.status_code == 200 and not response.json()['codearts_paused']
                    print('Explicit resume clears the persisted CodeArts pause; localhost E2E PASS')
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, timeout=5)


if __name__ == '__main__':
    asyncio.run(verify())
