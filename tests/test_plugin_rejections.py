import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from account_manager import AccountManager
from config import Settings
from main import app
from protection import DispatchProtection
from upstream_client import DONE, encode_event


class SegmentedStream(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


class PluginRejectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.guard = DispatchProtection(Path(folder) / 'guard.json')
        self.plugin = SimpleNamespace(chat=AsyncMock())
        pool = AccountManager(Settings(accounts=[]))
        self.enterContext(patch.object(app.state, 'api_key', b'fixture-key', create=True))
        self.enterContext(patch.object(app.state, 'pool', pool, create=True))
        web = SimpleNamespace(pool=pool, plugin=self.plugin, protection=self.guard)
        self.enterContext(patch.object(app.state, 'web', web, create=True))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url='http://gateway', transport=httpx.ASGITransport(app=app)))

    async def request(self, channel='codearts', stream=False, key='fixture-key'):
        return await self.client.post('/v1/chat/completions',
            headers={'Authorization': f'Bearer {key}'} if key else {},
            json={'model': f'{channel}/fixture-model', 'stream': stream,
                  'messages': [{'role': 'user', 'content': 'fixture'}]})

    async def test_codearts_http_rejection_preserves_status_and_pauses_only_codearts(self):
        def rejection(*args, **kwargs):
            return httpx.Response(403, json={'error': {
                'code': 'AUTH', 'message': 'codearts: model request failed with HTTP 403 fixture-secret'}})
        self.plugin.chat.side_effect = rejection
        response = await self.request()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error']['code'], 'upstream_forbidden')
        self.assertNotIn('fixture-secret', response.text)
        self.assertFalse(self.guard.codearts_paused)
        await self.request()
        self.assertFalse(self.guard.codearts_paused)
        await self.request()
        self.assertTrue(self.guard.codearts_paused)
        self.assertFalse(self.guard.paused)
        self.assertEqual((await self.request()).json()['error']['code'], 'codearts_paused')
        self.assertEqual(self.plugin.chat.await_count, 3)
        self.plugin.chat.side_effect = None
        self.plugin.chat.return_value = httpx.Response(200, json={'choices': []})
        self.assertEqual((await self.request('buddy')).status_code, 200)
        self.assertTrue(DispatchProtection(self.guard.path).codearts_paused)
        await self.guard.resume()
        self.assertFalse(DispatchProtection(self.guard.path).codearts_paused)

    async def test_pre_stream_http_rejection_sends_terminal_sse(self):
        self.plugin.chat.return_value = httpx.Response(403, json={'error': {
            'code': 'AUTH', 'message': 'codearts: model request failed with HTTP 403'}})
        response = await self.request(stream=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers['content-type'].startswith('text/event-stream'))
        terminal = json.loads(response.content.splitlines()[0].removeprefix(b'data: '))['error']
        self.assertEqual((terminal['code'], terminal['status']), ('upstream_forbidden', 403))
        self.assertNotIn('403', terminal['message'])
        self.assertTrue(response.content.endswith(DONE))
        self.assertFalse(self.guard.paused)

    async def test_codearts_sse_without_status_uses_known_adapter_message(self):
        event = encode_event({'choices': [], 'error': {'code': 'AUTH',
            'message': 'codearts: model request failed with HTTP 403'}})
        self.plugin.chat.return_value = httpx.Response(200,
            stream=SegmentedStream(event[:37], event[37:], DONE))
        response = await self.request(stream=True)
        terminal = json.loads(response.content.splitlines()[0].removeprefix(b'data: '))['error']
        self.assertEqual((terminal['code'], terminal['status']), ('upstream_forbidden', 403))
        self.assertFalse(self.guard.paused)

    async def test_buddy_segmented_stream_retains_prior_frames_and_reports_rejection(self):
        text = encode_event({'choices': [{'delta': {'content': 'fixture content about an unapproved channel'}}]})
        denied = encode_event({'choices': [], 'error': {
            'message': 'buddy: 请求被拦截，请重新发送 Illegal API invocation from an unapproved channel'}})
        self.plugin.chat.return_value = httpx.Response(200,
            stream=SegmentedStream(text + denied[:14], denied[14:] + DONE))
        response = await self.request('buddy', stream=True)
        self.assertTrue(response.content.startswith(text))
        terminal = json.loads(response.content.splitlines()[2].removeprefix(b'data: '))['error']
        self.assertEqual(terminal['code'], 'upstream_channel_rejected')
        self.assertNotIn('status', terminal)
        self.assertTrue(response.content.endswith(DONE))
        self.assertEqual(self.guard.reason, 'channel_verification')

    async def test_buddy_json_rejection_uses_reported_http_status(self):
        self.plugin.chat.return_value = httpx.Response(400, json={'error': {'code': 11128}})
        response = await self.request('buddy')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'upstream_channel_rejected')
        self.assertEqual(self.guard.reason, 'channel_verification')

    async def test_local_authentication_errors_do_not_dispatch(self):
        for supplied in ('', 'invalid'):
            response = await self.request(key=supplied)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()['error']['code'], 'invalid_api_key')
        self.plugin.chat.assert_not_awaited()

    async def test_success_stream_is_preserved(self):
        event = encode_event({'choices': [{'delta': {'content': 'fixture'}, 'finish_reason': 'stop'}]})
        self.plugin.chat.return_value = httpx.Response(200,
            stream=SegmentedStream(event[:22], event[22:], DONE))
        response = await self.request(stream=True)
        self.assertEqual(response.content, event + DONE)
        self.assertFalse(self.guard.paused)
