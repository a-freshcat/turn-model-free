"""Conservative local dispatch controls; no identity spoofing or detection bypass.

Only fixed categories and HTTP status are recorded. User prompts, upstream error
bodies, credentials, account names and URLs never enter the diagnostic snapshot.
"""
import json
import math
import os
import re
import tempfile
import time
from collections import deque
from contextvars import ContextVar
from pathlib import Path

import anyio
from failure_policy import is_transient_failure
from starlette.responses import JSONResponse

CURRENT_REQUEST = ContextVar('gateway_protection_request', default=None)
MESSAGES = {
    'manual': '已手动暂停模型调用。',
    'upstream_rejected': '上游拒绝或要求重新授权，已暂停，避免重复请求。',
    'channel_verification': '上游渠道校验未通过，已暂停，避免继续重试或换号。',
    'rate_limited': '上游返回限流，已暂停，避免继续消耗请求。',
    'repeated_failures': '短时间内多次出现上游故障，已暂停模型调用。',
    'state_unreadable': '保护状态文件无法读取，已暂停，请先检查文件。',
    'credential_store_unavailable': '无法确认持久凭据状态，已暂停调用并保留账号，请先检查凭据库。',
}


class ProtectionBlocked(Exception):
    def __init__(self, code='dispatch_paused', status=503, retry_after=None):
        self.code, self.status, self.retry_after = code, status, retry_after
        self.message = ('本机调用频率或并发已达上限，请稍后再试。' if status == 429
                        else '模型调用已暂停。请在管理页复制诊断信息，发给 AI 或维护者排查后再恢复。')
        if code == 'codearts_paused':
            self.message = 'CodeArts 连续被上游拒绝，已暂停该渠道。请在管理页核对后恢复。'
        elif code == 'buddy_paused':
            self.message = 'Buddy 上游拒绝了调用渠道，已暂停 Buddy。请在管理页核对后恢复。'
        if code == "gateway_updating":
            self.message = "桌面端正在升级重启，请稍后重试。"
        super().__init__(self.message)

    def response(self):
        return JSONResponse({'error': {'message': self.message, 'type': 'server_error',
            'code': self.code, 'param': None}}, status_code=self.status,
            headers={'Retry-After': str(self.retry_after)} if self.retry_after else {})


def _limit(name, default, ceiling):
    try:
        return max(1, min(ceiling, int(os.environ.get(name, default))))
    except ValueError:
        return default


class DispatchProtection:
    def __init__(self, path: Path, *, concurrency=None, per_minute=None):
        self.path = path
        self.concurrency = concurrency or _limit('GATEWAY_MAX_ACTIVE_CHATS', 3, 32)
        self.per_minute = per_minute or _limit('GATEWAY_MAX_DISPATCH_PER_MINUTE', 60, 600)
        self.lock = anyio.Lock()
        self.active = {}
        self.restarting = False
        self.starts, self.failures = deque(), deque()
        self.network_failures = deque()
        self.codearts_failures = deque()
        self.codearts_paused = False
        self.buddy_paused = False
        # 与 codearts_http_403 对称的失败计数：原实现单次 11128 就置
        # buddy_paused=True，一旦提示词清洗漏了某段文本，第一次真实会话
        # 就会把 Buddy 锁死。
        self.buddy_failures = deque()
        self.last_issue_at = 0
        self.paused, self.reason, self.occurred_at, self.http_status = False, '', 0, None
        self.persisted = True
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(state, dict) or type(state.get('paused')) is not bool:
                raise ValueError('invalid state')
            self.paused = state['paused']
            codearts_paused = state.get('codearts_paused', False)
            if type(codearts_paused) is not bool:
                raise ValueError('invalid CodeArts protection state')
            self.codearts_paused = codearts_paused
            buddy_paused = state.get('buddy_paused', False)
            if type(buddy_paused) is not bool:
                raise ValueError('invalid Buddy protection state')
            self.buddy_paused = buddy_paused
            # 未暂停时 `reason` 本来就该是空串：把它归一成 'state_unreadable' 会让
            # 页面显示「保护状态文件无法读取」，而文件其实好好的。只有真暂停时
            # 才需要一个可读原因。
            self.reason = (state.get('reason') if state.get('reason') in MESSAGES
                           else 'state_unreadable') if self.paused else ''
            when = state.get('occurred_at')
            self.occurred_at = when if type(when) in (int, float) and math.isfinite(when) else 0
            status = state.get('http_status')
            self.http_status = status if type(status) is int and 100 <= status <= 599 else None
        except FileNotFoundError:
            pass
        except (OSError, ValueError, UnicodeError):
            self.paused, self.reason, self.occurred_at = True, 'state_unreadable', time.time()
            self.persisted = False

    def check(self):
        if self.restarting:
            raise ProtectionBlocked('gateway_updating')
        if self.paused:
            raise ProtectionBlocked()

    async def begin_restart(self):
        async with self.lock:
            if self.active or self.restarting:
                return False
            self.restarting = True
            return True

    async def admit(self):
        async with self.lock:
            self.check()
            if len(self.active) >= self.concurrency:
                raise ProtectionBlocked('gateway_concurrency_limited', 429, 1)
            token, event = object(), anyio.Event()
            self.active[token] = event
            return token, event

    async def release(self, token):
        async with self.lock:
            self.active.pop(token, None)

    async def before_send(self, provider=None):
        """Count each local failover attempt and each plugin dispatch, not UI polling."""
        async with self.lock:
            self.check()
            if provider == 'codearts' and self.codearts_paused:
                raise ProtectionBlocked('codearts_paused', 403)
            if provider == 'buddy' and self.buddy_paused:
                raise ProtectionBlocked('buddy_paused', 403)
            now = time.monotonic()
            while self.starts and self.starts[0] <= now - 60:
                self.starts.popleft()
            if len(self.starts) >= self.per_minute:
                raise ProtectionBlocked('gateway_rate_limited', 429,
                    max(1, math.ceil(self.starts[0] + 60 - now)))
            self.starts.append(now)

    def _save(self):
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix='.protection-', suffix='.tmp', dir=self.path.parent)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump({'paused': self.paused, 'codearts_paused': self.codearts_paused,
                           'buddy_paused': self.buddy_paused, 'reason': self.reason,
                           'occurred_at': self.occurred_at, 'http_status': self.http_status}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
            self.persisted = True
        except OSError:
            self.persisted = False
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    async def pause(self, reason='manual', status=None):
        async with self.lock:
            if not self.paused:
                self.paused, self.reason, self.occurred_at = True, reason if reason in MESSAGES else 'manual', time.time()
                self.http_status = status if type(status) is int and 100 <= status <= 599 else None
                self._save()
            current = CURRENT_REQUEST.get()
            for token, event in self.active.items():
                if token is not current:
                    event.set()

    async def resume(self):
        async with self.lock:
            # Resume never changes account cooldown/disabled flags, tokens or quotas.
            self.paused, self.reason, self.http_status = False, '', None
            self.occurred_at = time.time()
            self.failures.clear()
            self.network_failures.clear()
            self.codearts_failures.clear()
            self.codearts_paused = False
            self.buddy_paused = False
            self.buddy_failures.clear()
            self.last_issue_at = 0
            self._save()
            if not self.persisted:
                self.paused, self.reason = True, 'state_unreadable'
                raise ProtectionBlocked()

    async def observe_failure(self, reason):
        if reason == 'buddy_channel_11128':
            # 原实现单次即暂停，第一次被拒就把 Buddy 锁死。上游的渠道校验
            # 会因 system prompt 里某段文本（`@` + path 语义词）而触发，
            # 探活请求太干净所以能过、真实会话必被拒。
            # 这里与 codearts_http_403 对齐：60 秒内 3 次才暂停，只锁本渠道。
            async with self.lock:
                now = time.monotonic()
                while self.buddy_failures and self.buddy_failures[0] <= now - 60:
                    self.buddy_failures.popleft()
                self.buddy_failures.append(now)
                self.last_issue_at = time.time()
                if not self.buddy_paused and len(self.buddy_failures) >= 3:
                    self.buddy_paused = True
                    self._save()
            return
        if reason == 'codearts_http_403':
            async with self.lock:
                now = time.monotonic()
                while self.codearts_failures and self.codearts_failures[0] <= now - 60:
                    self.codearts_failures.popleft()
                self.codearts_failures.append(now)
                self.last_issue_at = time.time()
                if not self.codearts_paused and len(self.codearts_failures) >= 3:
                    self.codearts_paused = True
                    self._save()
            return
        if is_transient_failure(reason):
            async with self.lock:
                self.network_failures.append(time.monotonic())
                self.last_issue_at = time.time()
            return  # Ordinary network faults never latch an account-security pause.
        # 单个账号的**本机凭据**失效（refresh_token 被 Google 作废、DPAPI 记录读不出、
        # 项目尚未就绪）是账号级问题，不是「上游在拒绝本网关」。这类失败已经由
        # `Lease.fail(reauth=True)` 把该账号停用、从调度里摘掉，不可能再被选中，
        # 因此没有任何理由顺带掐断同渠道其它健康账号与其它渠道。
        #
        # 之前的分类把 `antigravity_authorization` 和 401/403 归在一起 pause，
        # 结果是「一个号过期 → 全部渠道 503」。真实事故：sk0105… 的刷新令牌被
        # 作废，02:42:21 一次刷新触发全局暂停，健康的另一个 Antigravity 账号和
        # Gemini API Key 一起停摆。
        if reason in ('antigravity_authorization', 'gemini_key_invalid', 'gemini_missing_api_key',
                      'gemini_http_401', 'gemini_http_403'):
            async with self.lock:
                self.last_issue_at = time.time()
            return
        # Native drivers namespace HTTP failures; keep the same stop policy.
        if reason.startswith('antigravity_http_'):
            reason = reason.removeprefix('antigravity_')
        if reason in ('http_401', 'http_403', 'account_restricted'):
            await self.pause('upstream_rejected', int(reason[5:]) if reason.startswith('http_') else None)
        elif reason in ('http_429',):
            await self.pause('rate_limited', 429)
        elif reason == 'channel_11128':
            await self.pause('channel_verification')
        else:
            async with self.lock:
                now = time.monotonic()
                while self.failures and self.failures[0] <= now - 60:
                    self.failures.popleft()
                self.failures.append(now)
                self.last_issue_at = time.time()
                stop = len(self.failures) >= 3
            if stop:
                await self.pause('repeated_failures')

    async def snapshot(self):
        async with self.lock:
            while self.failures and self.failures[0] <= time.monotonic() - 60:
                self.failures.popleft()
            while self.network_failures and self.network_failures[0] <= time.monotonic() - 60:
                self.network_failures.popleft()
            while self.codearts_failures and self.codearts_failures[0] <= time.monotonic() - 60:
                self.codearts_failures.popleft()
            while self.buddy_failures and self.buddy_failures[0] <= time.monotonic() - 60:
                self.buddy_failures.popleft()
            return {'paused': self.paused, 'reason': self.reason,
                'codearts_paused': self.codearts_paused, 'recent_codearts_failure_count': len(self.codearts_failures),
                'buddy_paused': self.buddy_paused,
                'recent_buddy_failure_count': len(self.buddy_failures),
                'message': MESSAGES.get(self.reason, '模型调用保护已启用。'),
                'occurred_at': self.occurred_at, 'http_status': self.http_status,
                'active_requests': len(self.active), 'max_active_requests': self.concurrency,
                'max_dispatch_per_minute': self.per_minute, 'persisted': self.persisted,
                'recent_failure_count': len(self.failures),
                'recent_network_failure_count': len(self.network_failures),
                'last_issue_at': self.last_issue_at if (self.failures or self.network_failures
                    or self.codearts_failures or self.buddy_failures) else 0,
                'help': '暂停后请复制诊断信息，发给 AI 或维护者排查。请勿粘贴账号配置、Cookie 或令牌。'}


class ProtectionMiddleware:
    """Admission and cancellation cover both API/UI and both local/plugin routes."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        state = getattr(scope.get('app'), 'state', None)
        web = getattr(state, 'web', None)
        guard = getattr(web, 'protection', None)
        if getattr(web, 'pool', None) is not getattr(state, 'pool', None):
            guard = None
        if (scope['type'] != 'http' or scope.get('method') != 'POST'
                or scope.get('path') not in ('/v1/chat/completions', '/ui/chat', '/v1/images/generations', '/v1/search') or guard is None):
            return await self.app(scope, receive, send)
        try:
            token, event = await guard.admit()
        except ProtectionBlocked as exc:
            return await exc.response()(scope, receive, send)
        context = CURRENT_REQUEST.set(token)
        started = finished = streaming = interrupted = False

        async def relay(message):
            nonlocal started, finished, streaming
            if message['type'] == 'http.response.start':
                started = True
                streaming = any(k.lower() == b'content-type' and b'text/event-stream' in v
                                for k, v in message.get('headers', []))
            elif message['type'] == 'http.response.body' and not message.get('more_body', False):
                finished = True
            await send(message)

        try:
            async with anyio.create_task_group() as group:
                async def watch():
                    nonlocal interrupted
                    await event.wait()
                    interrupted = True
                    group.cancel_scope.cancel()
                group.start_soon(watch)
                try:
                    await self.app(scope, receive, relay)
                finally:
                    group.cancel_scope.cancel()
            if interrupted and not finished:
                if not started:
                    await ProtectionBlocked().response()(scope, receive, send)
                else:
                    body = b''
                    if streaming:
                        body = b'data: {"error":{"code":"dispatch_paused","message":"Dispatch paused; copy diagnostics from the dashboard for AI review."}}\n\n'
                    await send({'type':'http.response.body','body':body,'more_body':False})
        finally:
            CURRENT_REQUEST.reset(context)
            with anyio.CancelScope(shield=True):
                await guard.release(token)


async def observe_error_value(guard, raw, *, provider=None, http_status=200, observe_other=True):
    """Observe structured failures; return the category used by the gateway."""
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        value = None
    if isinstance(value, dict) and 'choices' in value and provider not in ('buddy', 'codearts'):
        return None
    error = value.get('error') if isinstance(value, dict) else None
    has_error = isinstance(error, dict)
    if not isinstance(error, dict):
        if isinstance(value, dict) and 'choices' not in value and value.get('code') in (
                11128, '11128', 11140, '11140', 401, 403, 429):
            error = value
        else:
            error = {}
    code = error.get('code')
    if type(code) not in (str, int):
        code = None
    if provider == 'trae' and code in ('trae_access_rejected', 'RATE_LIMIT'):
        # TRAE 的明确访问拒绝（U002）和短期限流只影响本次请求，不暂停渠道或其它渠道。
        return None
    reason = {11128: 'channel_11128', '11128': 'channel_11128',
              11140: 'account_restricted', '11140': 'account_restricted',
              401: 'http_401', 403: 'http_403', 429: 'http_429',
              '401': 'http_401', '403': 'http_403', '429': 'http_429'}.get(code)
    if provider == 'codearts' and reason not in ('channel_11128', 'account_restricted'):
        message = error.get('message')
        if (http_status == 403 or reason == 'http_403' or error.get('status') in (403, '403')
                or (isinstance(message, str) and re.match(r'^codearts: model request failed with HTTP 403(?:\s|$)', message))):
            reason = 'codearts_http_403'
    if provider == 'buddy' and reason != 'account_restricted':
        message = error.get('message', error.get('msg'))
        if reason == 'channel_11128' or (isinstance(message, str) and
                re.search(r'\bunapproved channel\b|未授权(?:调用)?渠道|上游拒绝此调用渠道', message, re.I)):
            reason = 'buddy_channel_11128'
    if not observe_other and reason != 'buddy_channel_11128':
        return None
    if reason or (has_error and 'choices' not in value):
        await guard.observe_failure(reason or 'upstream_error')
    return reason


class SSEProtectionObserver:
    def __init__(self, guard, provider=None):
        self.guard, self.pending = guard, bytearray()
        self.provider = provider

    async def feed(self, chunk):
        self.pending.extend(chunk)
        frames = []
        while True:
            boundary = re.search(rb'\r\n\r\n|\n\n|\r\r', self.pending)
            if boundary is None:
                if len(self.pending) > 1024 * 1024:
                    self.pending.clear()
                    await self.guard.pause('repeated_failures')
                return frames, False
            event = bytes(self.pending[:boundary.start()])
            frame = bytes(self.pending[:boundary.end()])
            del self.pending[:boundary.end()]
            data = b'\n'.join(line[5:].lstrip(b' ') for line in event.splitlines()
                              if line.startswith(b'data:'))
            if data and data != b'[DONE]':
                reason = await observe_error_value(self.guard, data, provider=self.provider)
                if reason in ('codearts_http_403', 'buddy_channel_11128'):
                    return frames, True
            if self.provider in ('buddy', 'codearts'):
                frames.append(frame)
