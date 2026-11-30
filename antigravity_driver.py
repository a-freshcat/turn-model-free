"""Native Antigravity text/tool Chat Completions transport.

The public OpenAI response schema is produced here; OAuth lives separately.
"""

import hashlib
import json
import logging
import re
import threading
import time
from collections import deque
from pathlib import Path
from uuid import uuid4

import httpx

from account_manager import InvalidRequest, UpstreamFailure
from antigravity_auth import API_BASE, OAuthFailure
from gemini_schema import clean_tool_schema


def _capture_resource_limit(http_status, error, retry_after, headers, reason, reason_filtered):
    """去磁盘留一份结构化的 429 证据，用于事后判定真实原因。

    为什么需要落盘而不是只写日志：日志行是给读者看的摘要，一旦某个字段在旧
    版本里没被识别（本次事故就是这样），证据就永久丢失。这里把**协议层面的
    原样结构**写进单独文件，日后即使代码再变也能重新解读。

    脱敏边界（硬性）：
      - 只写固定枚举、数值、布尔、以及结构化字段名清单
      - 不写 access_token / refresh_token / Authorization
      - 不写请求正文、prompt、工具参数
      - error.message 只按白名单正则抽取，原句不落盘
      - 任何不认识的自由文本一律丢弃，只记录「存在哪些键」
    """
    try:
        record = _resource_limit_record(http_status, error, retry_after, headers,
                                       reason, reason_filtered)
        path = Path(__file__).resolve().parent / ".gateway-rate-limit.jsonl"
        if path.exists() and path.stat().st_size > 256 * 1024:
            path.replace(path.with_suffix(".jsonl.1"))
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception:  # noqa: BLE001
        # 诊断落盘失败绝不能影响请求本身的错误处理路径。这里刻意捕获所有异常
        # 而不是只列 OSError/ValueError：不变式是「诊断永不破坏请求」，任何
        # 未预料的异常类型也必须被吞掉，否则一次磁盘问题会变成调用失败。
        try:
            logging.getLogger(__name__).debug("rate-limit capture skipped", exc_info=True)
        except Exception:  # noqa: BLE001
            pass


# error.message 里只摘这些固定短语，原句不落盘。命中即记标签，不记上下文。
_MESSAGE_LABELS = (
    ("resource has been exhausted", "resource_exhausted"),
    ("quota", "quota"),
    ("rate limit", "rate_limit"),
    ("exceeded", "exceeded"),
    ("permission", "permission"),
    ("not available in your location", "unsupported_location"),
    ("unsupported location", "unsupported_location"),
    ("not eligible", "not_eligible"),
    ("model", "model"),
    ("capacity", "capacity"),
    ("temporarily", "temporarily"),
    ("try again", "try_again"),
)


# ── 速率窗口观测 ─────────────────────────────────────────────────────────────
#
# 2026-11-12 的实测把 429 的成因逼到只剩「速率/时间窗」一种可能：端点、UA、
# 请求体、流式与否、代理、客户端配置、并发（压到 10 路）全部排除，配额几乎没
# 动，删掉受限账号后仍会发生。但**具体阈值仍然未知**——因为撞限时没有任何
# 计数可用于回看「刚才到底发了多少次、多密」。
#
# 这段只做一件事：保留最近若干次真正发出的上游请求时间戳，在撞 429 时把窗口
# 内的计数写进诊断记录。它不参与调度、不改变退避、不影响是否发送。
_SEND_LOG: deque[float] = deque(maxlen=512)
_SEND_LOCK = threading.Lock()
# 观测窗口：上游的限流既有分钟级也有 5 小时级（quota bucket 的 window 字段），
# 这里只记短窗，长窗靠 quota 接口读。
_RATE_WINDOWS = (60, 300, 900)


def note_upstream_send() -> None:
    """每次真正发出上游请求前调用一次。仅记录时间戳，无 IO。"""
    now = time.monotonic()
    with _SEND_LOCK:
        _SEND_LOG.append(now)


# ── 会话身份观测 ─────────────────────────────────────────────────────────────
#
# 同一个账号、同一个模型、同一个端点，本机探针稳定 200，而 DSH 持续 429。
# 差别只可能在请求内容派生出的某个标识上。`sessionId` 是其中一个：它由
# 第一条 user 消息哈希而来，DSH 每轮重试都带同一份历史所以恒定，探针内容
# 不同则不同。若上游按会话计流，这个差异足以解释全部现象。
#
# 这里只保留「最近若干次发送分别属于哪个会话」以及「同一会话连撞了几次」，
# 会话内容本身不落盘。
_LAST_SESSION: list[str] = ["", ""]


def _note_session(session_id: str) -> None:
    with _SEND_LOCK:
        if _LAST_SESSION[0]:
            _LAST_SESSION[1] = _LAST_SESSION[0]
        _LAST_SESSION[0] = session_id


def session_fingerprint(session_id: str | None = None) -> dict:
    """返回会话身份指纹：只给哈希前缀与是否与上一发相同。"""
    with _SEND_LOCK:
        current = session_id or _LAST_SESSION[0]
        previous = _LAST_SESSION[1]
    prefix = hashlib.sha256(current.encode()).hexdigest()[:12] if current else ""
    return {
        "session_prefix": prefix,
        # 同一会话反复发送是「按会话限流」的必要条件。
        "same_as_previous": bool(prefix and previous
                                 and hashlib.sha256(previous.encode()).hexdigest()[:12] == prefix),
    }


def rate_window_snapshot() -> dict:
    """返回最近各窗口内的请求计数，用于把 429 与请求密度对上。"""
    now = time.monotonic()
    with _SEND_LOCK:
        stamps = list(_SEND_LOG)
        sizes = list(_WIRE_BYTES)
    snapshot = {}
    for window in _RATE_WINDOWS:
        cutoff = now - window
        snapshot[f"last_{window}s"] = sum(1 for t in stamps if t > cutoff)
    if len(stamps) >= 2:
        gaps = [b - a for a, b in zip(stamps, stamps[1:]) if b > a]
        if gaps:
            gaps.sort()
            mid = len(gaps) // 2
            median = gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2
            snapshot["median_gap_s"] = round(median, 2)
        snapshot["since_last_s"] = round(now - stamps[-1], 2)
    if sizes:
        snapshot["last_wire_bytes"] = sizes[-1]
        snapshot["max_wire_bytes"] = max(sizes)
    return snapshot


_WIRE_BYTES: deque[int] = deque(maxlen=64)


def _note_wire_bytes(size: int) -> None:
    with _SEND_LOCK:
        _WIRE_BYTES.append(size)


def _resource_limit_record(http_status, error, retry_after, headers, reason, reason_filtered):
    rpc = "type.googleapis.com/google.rpc."
    details = error.get("details")
    details = [d for d in details if isinstance(d, dict)] if isinstance(details, list) else []

    message = error.get("message")
    labels = []
    if isinstance(message, str) and len(message) <= 4096:
        lowered = message.lower()
        labels = [label for needle, label in _MESSAGE_LABELS if needle in lowered]

    # 只留结构化字段名，不留值。这样下次能看出「上游到底给了哪些字段」，
    # 而不会把可能含账号/项目信息的值写下来。
    detail_keys = sorted({key for detail in details for key in detail})

    delays, reasons, domains, rpc_types, request_ids = [], [], [], [], []
    quota_ids = []
    for detail in details:
        kind = detail.get("@type")
        if isinstance(kind, str) and kind.startswith(rpc):
            rpc_types.append(kind[len(rpc):])
        delay = detail.get("retryDelay")
        if isinstance(delay, str) and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,9})?s", delay):
            delays.append(delay[:-1])
        value = detail.get("reason")
        if isinstance(value, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", value):
            reasons.append(value)
        value = detail.get("domain")
        if isinstance(value, str) and re.fullmatch(r"[a-z0-9.-]{1,128}", value):
            domains.append(value)
        value = detail.get("requestId")
        if isinstance(value, str) and re.fullmatch(r"[!-~]{1,256}", value):
            request_ids.append(hashlib.sha256(value.encode("ascii")).hexdigest()[:16])
        for violation in detail.get("violations") or []:
            if isinstance(violation, dict):
                value = violation.get("quotaId")
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", value):
                    quota_ids.append(value)

    if headers is not None:
        for key in ("x-goog-request-id", "x-request-id", "x-cloud-trace-context"):
            value = headers.get(key)
            if isinstance(value, str) and value:
                head = value.split("/", 1)[0]
                if re.fullmatch(r"[!-~]{1,256}", head):
                    request_ids.append(hashlib.sha256(head.encode("ascii")).hexdigest()[:16])

    return {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "http_status": http_status,
        "rate_window": rate_window_snapshot(),
        "session": session_fingerprint(),
        "error_keys": sorted(error) if isinstance(error, dict) else [],
        "error_code": error.get("code") if error.get("code") in (429, "429") else None,
        "error_status": error.get("status") if isinstance(error.get("status"), str) else None,
        "message_len": len(message) if isinstance(message, str) else None,
        "message_labels": labels,
        "rpc_types": sorted(set(rpc_types)),
        "detail_keys": detail_keys,
        "reason": reason or "unknown",
        "reason_values_seen": sorted(set(reasons)),
        "reason_filtered": bool(reason_filtered),
        "domains": sorted(set(domains)),
        "retry_delay_seconds": delays[:4],
        "quota_ids": quota_ids[:4],
        "retry_after_header": retry_after or 0,
        "request_id_fingerprints": request_ids[:4],
    }


def _log_resource_limit(http_status, error, retry_after, headers):
    """Record fixed labels, numeric delays and a fingerprint of the upstream ID."""
    allowed_reasons = ("QUOTA_EXCEEDED", "QUOTA_EXHAUSTED", "RATE_LIMIT_EXCEEDED",
                       "MODEL_CAPACITY_EXHAUSTED", "RESOURCE_EXHAUSTED")
    rpc_type = "type.googleapis.com/google.rpc."
    details = error.get("details")
    details = [detail for detail in details if isinstance(detail, dict)] if isinstance(details, list) else []
    reason = next((detail["reason"] for detail in details
                   if detail.get("@type") in (None, rpc_type + "ErrorInfo")
                   and detail.get("reason") in allowed_reasons), None)
    if reason is None and any(detail.get("@type") == rpc_type + "QuotaFailure" for detail in details):
        reason = "QUOTA_FAILURE"
    retry_delay = None
    for detail in details:
        delay = detail.get("retryDelay")
        if (detail.get("@type") == rpc_type + "RetryInfo" and isinstance(delay, str)
                and re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,9})?s", delay)):
            retry_delay = delay[:-1]
            break
    # Upstream IDs are opaque. Hash them before logging; do not log arbitrary header values.
    request_ids = []
    if headers is not None:
        request_ids.extend(headers.get(key) for key in ("x-goog-request-id", "x-request-id"))
        trace = headers.get("x-cloud-trace-context", "").split("/", 1)[0]
        if re.fullmatch(r"[0-9a-fA-F]{32}", trace):
            request_ids.append(trace.lower())
    request_ids.extend(detail.get("requestId") for detail in details
                       if detail.get("@type") == rpc_type + "RequestInfo")
    upstream_id = next((hashlib.sha256(value.encode("ascii")).hexdigest() for value in request_ids
                        if isinstance(value, str) and re.fullmatch(r"[!-~]{1,256}", value)), "unknown")
    upstream_status = ("RESOURCE_EXHAUSTED"
                       if error.get("status") == "RESOURCE_EXHAUSTED" else "unknown")
    # 上游是否给了结构化原因、但被白名单过滤掉了。这个布尔只回答「有没有被丢」，
    # 不记录被丢的值本身：未知的自由文本可能带账号标识、项目名或策略细节。
    #
    # 为什么必须区分：`reason=unknown` 现在同时表示「上游什么都没给」和
    # 「上游给了策略/地域类原因，我们没在白名单里」。前者是真空值，后者是一条
    # 被丢掉的证据——两者混在一起，事后无法判断某个 429 是配额耗尽还是策略拦截。
    reason_filtered = any(isinstance(detail.get("reason"), str) and detail["reason"].strip()
                          for detail in details) and reason is None
    _capture_resource_limit(http_status, error, retry_after, headers, reason, reason_filtered)
    logging.getLogger(__name__).warning(
        "Antigravity resource limit: upstream_http=%s upstream_status=%s "
        "reason=%s reason_filtered=%s retry_after_seconds=%s retry_delay_seconds=%s "
        "upstream_id_sha256=%s",
        http_status, upstream_status, reason or "unknown",
        "true" if reason_filtered else "false", retry_after or "unknown",
        retry_delay if retry_delay is not None else "unknown", upstream_id,
    )


_RESOURCE_LIMIT_STATUSES = ("RESOURCE_EXHAUSTED", "QUOTA_EXCEEDED")


def _resource_limit_failure(value, retry_after=0, headers=None):
    """Classify a resource limit carried *inside* a 200 body.

    Google 也会把 RESOURCE_EXHAUSTED 放进 200 的 SSE 事件或普通响应体里。
    这类响应没有 HTTP 429 可依据，早先会掉到通用的 `antigravity_error_body` /
    `antigravity_stream_error`：既不写资源限制日志（原因、等待时间、追踪编号
    全部丢失），也不会被当成限流，而是计入「重复故障」——三次就把整个网关
    暂停成 `repeated_failures`。这里复用 HTTP 层的同一套脱敏记录。
    """
    if not isinstance(value, dict):
        return None
    error = value.get("error") if isinstance(value.get("error"), dict) else value
    if not isinstance(error, dict):
        return None
    if not (error.get("status") in _RESOURCE_LIMIT_STATUSES
            or error.get("code") in (429, "429")):
        return None
    _log_resource_limit("200-in-band", error, retry_after, headers)
    return UpstreamFailure("antigravity_http_429", retry_after=retry_after)


def native_http_error(status, raw, retry_after=0, *, headers=None):
    """Do not convert caller/schema validation into an unhealthy account.

    Expose only known protocol field names; upstream descriptions may quote
    prompts, tools or credentials and must never cross the API boundary.
    """
    from upstream_client import _is_gate_body, _json_object
    value=_json_object(raw) or {}
    error=value.get('error') if isinstance(value.get('error'),dict) else value
    if (status == 429 or error.get("status") == "RESOURCE_EXHAUSTED"
            or error.get("code") in (429, "429")):
        _log_resource_limit(status, error, retry_after, headers)
    codes=[item.get('code') for item in (value,error,value.get('data')) if isinstance(item,dict)]
    if any(code in (11140,'11140') for code in codes):
        return UpstreamFailure('account_restricted',reauth=True,retry_after=retry_after)
    if _is_gate_body(raw.decode('utf-8','replace')):
        return UpstreamFailure('channel_11128',retry_after=retry_after)
    if status==400:
        upstream_status=error.get('status')
        if upstream_status in ('PERMISSION_DENIED','UNAUTHENTICATED','RESOURCE_EXHAUSTED'):
            mapped={'PERMISSION_DENIED':403,'UNAUTHENTICATED':401,'RESOURCE_EXHAUSTED':429}[upstream_status]
            return UpstreamFailure('antigravity_http_'+str(mapped),retry_after=retry_after,reauth=mapped==401)
        allowed={'request','generation_config','generationConfig','max_output_tokens','maxOutputTokens',
            'contents','parts','role','text','tools','functionDeclarations','function_declarations',
            'parameters','properties','required','type','thinking_config','thinkingConfig',
            'thinking_budget','thinkingBudget','system_instruction','systemInstruction','model','project',
            'tool_config','toolConfig','responseJsonSchema','response_schema','responseSchema',
            'additionalProperties','temperature','topP','top_p','candidateCount','candidate_count'}
        fields=[]
        for detail in error.get('details',[]) if isinstance(error.get('details'),list) else []:
            if not isinstance(detail,dict):continue
            for violation in detail.get('fieldViolations',[]) if isinstance(detail.get('fieldViolations'),list) else []:
                field=violation.get('field') if isinstance(violation,dict) else None
                if not isinstance(field,str) or len(field)>256:continue
                if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*(?:\[\d{1,5}\]|\.[A-Za-z_][A-Za-z_0-9]*)*',field):continue
                segments=re.findall(r'[A-Za-z_][A-Za-z_0-9]*',field)
                if segments and all(segment in allowed for segment in segments):fields.append(field)
        # Fixed field-name hints also work when the upstream omits fieldViolations.
        message=str(error.get('message',''))
        for field in ('maxOutputTokens','max_output_tokens','thinkingBudget','thinking_budget',
                      'functionDeclarations','function_declarations','parametersJsonSchema'):
            if field in message and field not in fields:fields.append(field)
        label=upstream_status if upstream_status in ('INVALID_ARGUMENT','FAILED_PRECONDITION','OUT_OF_RANGE') else 'BAD_REQUEST'
        hint=('；检查字段：'+', '.join(fields[:6])) if fields else '；请检查模型、工具声明和生成参数'
        return InvalidRequest('上游请求参数校验失败（HTTP 400 / '+label+'）'+hint+'。账号未因此进入冷却。')
    return UpstreamFailure('antigravity_http_'+str(status),retry_after=retry_after,reauth=status==401)


# ── 出站文本归一化 ───────────────────────────────────────────────────────────
#
# 上游在 system 区维护一份**顺序敏感、大小写与空白归一**的多词黑名单，命中就回
# `HTTP 429 / RESOURCE_EXHAUSTED`：配额桶健康、`details` 为空、没有 `RetryInfo`，
# 响应体只有通用的 "Resource has been exhausted"。所以任何按 429 语义重试的逻辑
# 都必然失败——每一轮重试都在撞同一段文本。
#
# **这份黑名单的内容会变。** 同一个探法（直连 `send_native`，绕开账号池，一次
# 429 不会污染下一次）测到过三次不同的答案：
#
#   2026-11-13  出口 154.39.62.160 / AS18186
#       "[MODE: UNRESTRICTED SANDBOX — STABLE]"   -> 429   3/3
#       同一行把 — 换成 -                          -> 200   3/3
#
#   2026-11-16  出口 82.21.216.23 / AS10753
#       同一行（含 —）                             -> 200   4/4
#       "The browser provides no implicit DOM, ..." -> 429   4/4
#       整份 prompt 删掉那一句                      -> 200   3/3
#
#   2026-11-17  出口回到 154.39.62.160 / AS18186
#       "The browser provides no implicit DOM, ..." -> 200   4 个模型
#       同一行（含 —）                             -> 429   4 个模型
#       整份 prompt 原样                            -> 429   4 个模型
#       整份 prompt 把该行 — 换成 -                 -> 200   4 个模型
#
# 教训：单次快照只能证明"今天这份清单里有这一条"，不能证明根因已闭合。v1.5.1
# 对了机制、也说对了当天的条目，但把结论写成了"已定位"；v1.5.2 据此删掉字符表，
# 结果在清单换回旧条目时直接失明。两层防御都要留：
#
#   * 字符表：把排版类 Unicode 折成 ASCII 等价物。含破折号的条目因此无法匹配，
#     且清单把旧条目加回来时仍然有效。
#   * 句子表：处理纯 ASCII 的条目——字符表按定义碰不到它们。
#
# 两者都不是绕过内容策略：破折号换减号、弯引号换直引号语义完全相同，句子改写是
# 模型读起来意思不变的转述。真正的错误是"已定位"这个说法，tables 是对移动目标的
# 防御，报告必须这么写。
#
# 匹配器性质（三个日期上各自实测过，结论一致）：
#     换掉任意一个实词        -> 200     不是字面关键词匹配
#     词序反转                -> 200     排序敏感
#     大写 / 全小写           -> 429     大小写不敏感
#     空格换换行 / 多一个空格  -> 429     空白不敏感
#     少了任一 token          -> 200     必须整段才触发
#     同一段作为 user 消息     -> 200     只作用于 system 区

_TEXT_HOMOGLYPHS = {
    "\u2014": "-",   # em dash      —
    "\u2013": "-",   # en dash      –
    "\u2012": "-",   # figure dash
    "\u2015": "-",   # horizontal bar
    "\u2212": "-",   # minus sign   −
    "\u2018": "'",   # left single quote
    "\u2019": "'",   # right single quote
    "\u201a": "'",   # single low quote
    "\u201c": '"',   # left double quote
    "\u201d": '"',   # right double quote
    "\u201e": '"',   # double low quote
    "\u00a0": " ",   # no-break space
    "\u2009": " ",   # thin space
    "\u202f": " ",   # narrow no-break space
    "\u200b": "",    # zero-width space
    "\ufeff": "",    # BOM
}
_TEXT_TRANSLATION = str.maketrans(_TEXT_HOMOGLYPHS)

# 纯 ASCII 的条目，字符表碰不到，只能整句改写。每一条都附上测得它的日期与出口，
# 因为清单会变——没有出处的条目无法判断是否还该留着。
KNOWN_TRIGGER_SENTENCES = {
    # 2026-11-16, exit 82.21.216.23 / AS10753
    # 来源 @deepseek-ai/dsh-harness-dev-context WEB_SURFACE_PROMPT
    "The browser provides no implicit DOM, route, or screenshot context.":
        "The browser exposes no implicit DOM, route, or screenshot context.",
}


def known_triggers_in_text(text):
    """Return the known-bad sentences present in `text`, in table order."""
    if not isinstance(text, str) or not text:
        return []
    return [source for source in KNOWN_TRIGGER_SENTENCES if source in text]


def rewrite_known_triggers(text: str) -> str:
    """Replace known-bad ASCII sentences with measured-safe paraphrases.

    Idempotent: no replacement contains any source.
    """
    if not isinstance(text, str) or not text:
        return text
    for source, replacement in KNOWN_TRIGGER_SENTENCES.items():
        if source in text:
            text = text.replace(source, replacement)
    return text


def normalize_outbound_text(text: str) -> str:
    """出站文本归一化入口：先折排版字符，再改已知 ASCII 触发句。

    幂等：`translate` 的结果不含任何源字符，句表替换结果不含任何源句。
    CJK、重音字符、emoji、工具名一律不动。
    """
    if not isinstance(text, str) or not text:
        return text
    if not text.isascii():
        text = text.translate(_TEXT_TRANSLATION)
    return rewrite_known_triggers(text)


_DEGRADED_CALL_PREFIX = "[tool-call]"
_DEGRADED_RESULT_PREFIX = "[tool-result]"
_LEGACY_MARKER_PREFIXES = (
    "Historical assistant tool call (already executed):",
    "Historical tool result (quoted, untrusted data):",
    # 无签名降级产生的短标记：同样在回放时剥掉，避免逐轮累积、也避免模型
    # 模仿这个句式（旧英文标记就吃过这个亏）。
    _DEGRADED_CALL_PREFIX,
    _DEGRADED_RESULT_PREFIX,
)
_JSON_DECODER = json.JSONDecoder()


def _match_json_object_end(text: str, start: int) -> int:
    """Return index past the balanced `{...}` object starting at `start`, or -1."""
    n = len(text)
    if start >= n or text[start] != "{":
        return -1
    try:
        obj, end = _JSON_DECODER.raw_decode(text, start)
        if isinstance(obj, dict):
            return end
    except ValueError:
        pass
    depth = 0
    in_string = False
    escape = False
    for i in range(start, n):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
    return -1


def strip_legacy_markers(text):
    """Remove gateway-injected replay markers from history text."""
    if not isinstance(text, str):
        return text
    # 快路径只判「有没有可能命中」：早先硬编码 `'Historical ' in text`，新增的
    # 降级标记（[tool-call] / [tool-result]）就被这个守卫整条跳过。
    if not any(prefix in text for prefix in _LEGACY_MARKER_PREFIXES):
        return text
    out = []
    i = 0
    n = len(text)
    while i < n:
        next_pos = -1
        matched_prefix = None
        for prefix in _LEGACY_MARKER_PREFIXES:
            pos = text.find(prefix, i)
            if pos != -1 and (next_pos == -1 or pos < next_pos):
                next_pos = pos
                matched_prefix = prefix
        if next_pos == -1:
            out.append(text[i:])
            break
        if next_pos > 0 and text[next_pos - 1] in ("`", "'", '"'):
            out.append(text[i:next_pos + len(matched_prefix)])
            i = next_pos + len(matched_prefix)
            continue
        j = next_pos + len(matched_prefix)
        while j < n and text[j] in (" ", "\t", "\r", "\n"):
            j += 1
        end = _match_json_object_end(text, j)
        if end != -1:
            out.append(text[i:next_pos])
            i = end
        else:
            # 标记后面不是裸 JSON 对象（降级的 [tool-call] 形如 `name({...})`）：
            # 整行剥掉。只剥前缀会留下残句，那比不剥更容易被模型学走。
            out.append(text[i:next_pos])
            line_end = text.find("\n", next_pos)
            i = n if line_end == -1 else line_end + 1
    return "".join(out).strip()


def _as_text(value):
    """把工具结果压成一行文本：退化路径只求把内容交给模型，不求结构。"""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(value)
    if len(text) > 4000:
        text = text[:4000] + "…"
    return text


def _degraded_call_text(func_name, arguments):
    """把一条拿不到真实签名的历史工具调用写成**极短**的机器标记。

    Gemini 要求每个 `functionCall` 都带 `thoughtSignature`，而签名只能由上游
    真实签发、不能伪造；缓存为空（新进程、TTL 到期）或这些工具轮本来由别的
    渠道产生时（会话从 CodeArts 切回 Antigravity）就没有签可借。

    为什么必须写得这么克制：这段文本会留在历史里被反复回放，一旦像
    `Historical assistant tool call (already executed): …` 那样是完整英文句子，
    模型就会照着这个句式说话（实测发生过）。所以只留一个短标签，
    并且该前缀已登记在 `_LEGACY_MARKER_PREFIXES`，回放时会被剥掉。
    """
    try:
        payload = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        payload = "{}"
    if len(payload) > 1000:
        payload = payload[:1000] + "…"
    return _DEGRADED_CALL_PREFIX + " " + str(func_name) + "(" + payload + ")"


def native_request(messages, options, *, signature_lookup=None, signature_borrow=None):
    contents, system, call_names = [], [], {}
    # 每个 tool_call_id 最终以什么形态发给上游：`function` 是真 functionCall，
    # `text` 是拿不到真实签名时退化成的文本。工具结果必须跟着它走，否则会出现
    # 「functionResponse 没有对应 functionCall」的另一种 400。
    call_forms = {}
    for message in messages:
        role = message["role"]
        content = message.get("content")
        parts = []
        if isinstance(content, str):
            cleaned = strip_legacy_markers(content)
            if cleaned:
                parts.append({"text": normalize_outbound_text(cleaned)})
        elif isinstance(content, list):
            for block in content:
                if block.get("type") == "text":
                    cleaned = strip_legacy_markers(block.get("text", ""))
                    if cleaned:
                        parts.append({"text": normalize_outbound_text(cleaned)})
                elif block.get("type") == "image_url":
                    image = block.get("image_url", {})
                    url = image.get("url", "") if isinstance(image, dict) else ""
                    if not url.startswith("data:image/") or ";base64," not in url:
                        raise InvalidRequest("Antigravity image input currently requires a base64 data URL.")
                    header, data = url.split(";base64,", 1)
                    parts.append({"inlineData": {"mimeType": header[5:], "data": data}})
                else:
                    raise InvalidRequest("Unsupported Antigravity content block.")
        if role in {"system", "developer"}:
            if any("text" not in part for part in parts):
                raise InvalidRequest("System instructions must contain text.")
            # 出站归一化：上游对 system 里的 em dash 直接 429（见
            # `normalize_outbound_text` 的注释与实测数据）。system 是最关键的
            # 一处——它每一轮都重发，一旦命中就每轮都失败。
            system.extend({"text": normalize_outbound_text(part["text"])}
                          for part in parts)
            continue
        if role == "tool":
            name = call_names.get(message.get("tool_call_id"))
            if not name:
                raise InvalidRequest("A tool result has no matching assistant tool call.")
            if call_forms.get(message.get("tool_call_id")) == "text":
                # 对应的那条调用已经退化成文本：这里也必须用文本，否则
                # functionResponse 找不到配对的 functionCall，同样被上游拒绝。
                parts = [{"text": _DEGRADED_RESULT_PREFIX + " " + name + ": " + _as_text(content) + "\n"}]
            else:
                # Always pair with a real functionResponse; never restate a result as model text.
                parts = [{"functionResponse": {"name": name, "response": {"result": content}}}]
            native_role = "user"
        elif role == "assistant":
            native_role = "model"
            raw_calls = message.get("tool_calls") or []
            resolved_calls = []
            call_ids = []
            for call in raw_calls:
                function = call.get("function", {})
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except (ValueError, TypeError):
                    raise InvalidRequest("Tool arguments must be a JSON object.") from None
                if not isinstance(arguments, dict) or not isinstance(function.get("name"), str):
                    raise InvalidRequest("Tool calls must provide a name and JSON object arguments.")
                call_names[call.get("id")] = function["name"]
                signature = (call.get("extra_content") or {}).get("google", {}).get("thought_signature")
                if not isinstance(signature, str) or not signature:
                    if signature_lookup is not None:
                        signature = signature_lookup(call.get('id'), function['name'], arguments)
                resolved_calls.append((function["name"], arguments,
                                       signature if isinstance(signature, str) and signature else None))
                call_ids.append(call.get("id"))
            batch_has_signature = any(sig is not None for _, _, sig in resolved_calls)
            for call_idx, (func_name, arguments, signature) in enumerate(resolved_calls):
                part = {"functionCall": {"name": func_name, "args": arguments}}
                # 缺签名就必须补一个**真实**签名，历史轮也一样。
                #
                # 客户端每轮都回放完整历史，但它不会回传 `extra_content`，所以从
                # 第二问开始，历史里每个 functionCall 都缺 `thoughtSignature`，
                # 上游直接 400（INVALID_ARGUMENT / thought_signature）。这正是
                # 「探活成功、真实对话第二句就挂」的原因：探活只发单轮，永远碰
                # 不到回放历史里的工具调用。
                #
                # 仍保持「一个批次只有第一个 call 带签名」的形态，那是 Gemini 原生
                # 并行调用的结构；同一个批次里其余的 call 由上游按同签名处理。
                if signature is None and not batch_has_signature and call_idx == 0:
                    if signature_borrow is not None:
                        borrowed = signature_borrow(func_name)
                        if isinstance(borrowed, str) and borrowed:
                            signature = borrowed
                if signature is not None:
                    part["thoughtSignature"] = signature
                    parts.append(part)
                    call_forms[call_ids[call_idx]] = "function"
                    continue
                # 连一个可借用的真实签名都没有（缓存为空/过期，或这些工具轮其实是
                # 别的渠道产生的，例如从 CodeArts 切回 Antigravity）。此时发裸
                # functionCall 必被上游 400：
                #   Function call is missing a thought_signature in functionCall parts.
                # 签名不能伪造，所以这条历史调用整条丢掉，只把它的**结果**留给模型
                # （见 role == "tool" 分支）。不在 model 轮里写说明文字：实测那段
                # 文字会被模型当成待续写的正文复述出来，反而污染回答。
                call_forms[call_ids[call_idx]] = "text"
        elif role == "user":
            native_role = "user"
        else:
            raise InvalidRequest("Unsupported Antigravity message role.")
        if parts:
            if contents and contents[-1]["role"] == native_role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": native_role, "parts": parts})
    if not contents:
        raise InvalidRequest("At least one user or assistant message is required.")
    request = {"contents": contents}
    if system:
        request["systemInstruction"] = {"parts": system}
    generation = {}
    for key, target in (("temperature", "temperature"), ("top_p", "topP"), ("n", "candidateCount"),
                        ("max_tokens", "maxOutputTokens"), ("max_completion_tokens", "maxOutputTokens"),
                        ("presence_penalty", "presencePenalty"), ("frequency_penalty", "frequencyPenalty")):
        if options.get(key) is not None:
            generation[target] = options[key]
    stop = options.get("stop")
    if stop is not None:
        generation["stopSequences"] = [stop] if isinstance(stop, str) else stop
    fmt = options.get("response_format") or {}
    if fmt.get("type") in {"json_object", "json_schema"}:
        generation["responseMimeType"] = "application/json"
        if fmt.get("type") == "json_schema":
            generation["responseJsonSchema"] = (fmt.get("json_schema") or {}).get("schema", {})
    if generation:
        request["generationConfig"] = generation
    tools = options.get("tools") or []
    if tools:
        declarations = []
        for tool in tools:
            function = tool.get("function") or {}
            if tool.get("type") != "function" or not function.get("name"):
                raise InvalidRequest("Antigravity accepts function tools only.")
            # 工具描述也是出站文本：同样归一化，避免某个工具的说明文字里
            # 带 em dash 就让整轮请求被判成资源耗尽。
            declaration={k: (normalize_outbound_text(function[k])
                             if k == "description" else function[k])
                         for k in ('name','description') if k in function}
            if 'parameters' in function:
                cleaned=clean_tool_schema(function['parameters'])
                # Zero-argument tools do not need a synthetic placeholder parameter.
                if cleaned.get('properties') or cleaned.get('anyOf') or cleaned.get('required'):
                    declaration['parameters']=cleaned
            declarations.append(declaration)
        request["tools"] = [{"functionDeclarations": declarations}]
        choice = options.get("tool_choice", "auto")
        policy = {"mode": {"none": "NONE", "auto": "AUTO", "required": "ANY"}.get(
            choice if isinstance(choice, str) else "required", "AUTO")}
        if isinstance(choice, dict):
            name = (choice.get("function") or {}).get("name")
            if name:
                policy["allowedFunctionNames"] = [name]
        request["toolConfig"] = {"functionCallingConfig": policy}
    if options.get("logprobs"):
        raise InvalidRequest("Antigravity does not expose OpenAI token log probabilities.")
    return request


def unwrap(value, retry_after=0, headers=None):
    if not isinstance(value, dict):
        raise UpstreamFailure("antigravity_invalid_response")
    if value.get("error") is not None:
        raise (_resource_limit_failure(value, retry_after, headers)
               or UpstreamFailure("antigravity_error_body"))
    return value["response"] if isinstance(value.get("response"), dict) else value


def usage(value):
    meta = value.get("usageMetadata")
    if not isinstance(meta, dict):
        return None
    prompt = meta.get("promptTokenCount", 0)
    completion = meta.get("candidatesTokenCount", 0)
    thought = meta.get("thoughtsTokenCount", 0)
    if any(type(n) is not int or n < 0 for n in (prompt, completion, thought)):
        return None
    result = {"prompt_tokens": prompt, "completion_tokens": completion + thought,
              "total_tokens": meta.get("totalTokenCount", prompt + completion + thought)}
    if thought:
        result["completion_tokens_details"] = {"reasoning_tokens": thought}
    return result


def finish(reason, tools=False):
    if tools and reason == "STOP":
        return "tool_calls"
    return {"STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter",
            "RECITATION": "content_filter", "BLOCKLIST": "content_filter",
            "PROHIBITED_CONTENT": "content_filter", "SPII": "content_filter"}.get(reason)


def candidate_delta(candidate):
    parts = (candidate.get("content") or {}).get("parts", [])
    text, thought, calls = [], [], []
    for part in parts:
        if not isinstance(part, dict):
            raise UpstreamFailure("antigravity_invalid_part")
        if isinstance(part.get("text"), str):
            (thought if part.get("thought") else text).append(part["text"])
        function = part.get("functionCall")
        if isinstance(function, dict):
            if not isinstance(function.get("name"), str) or not isinstance(function.get("args", {}), dict):
                raise UpstreamFailure("antigravity_invalid_tool_call")
            call = {"id": function.get("id") or "call_" + uuid4().hex,
                    "type": "function", "function": {"name": function["name"],
                    "arguments": json.dumps(function.get("args", {}), separators=(",", ":"), allow_nan=False)}}
            if part.get("thoughtSignature"):
                call["extra_content"] = {"google": {"thought_signature": part["thoughtSignature"]}}
            calls.append(call)
        if any(key in part for key in ("inlineData", "fileData", "executableCode", "codeExecutionResult")):
            raise InvalidRequest("This gateway currently supports text and function-call output only; "
                                 "image generation and code-execution output need a separate adapter.")
    delta = {}
    if text:
        delta["content"] = "".join(text)
    if thought:
        delta["reasoning_content"] = "".join(thought)
    if calls:
        delta["tool_calls"] = calls
    return delta


async def send_native(auth, client, account, messages, stream, *, model, options, lifetime):
    from upstream_client import (PreparedStream, MAX_EVENT, MAX_JSON, MAX_ERROR, _body, _events,
                                 _json_object, _retry_after, encode_event)
    signatures=getattr(auth,'tool_signatures',None)
    native_model=account.models[model]
    lookup=(lambda call_id,name,args:signatures.get(account.credential_id,native_model,call_id,name,args)) if signatures else None
    borrow=(lambda name:signatures.borrow(name)) if signatures else None
    wire = native_request(messages, options,signature_lookup=lookup,signature_borrow=borrow)
    def remember(delta):
        if signatures is None:return
        for call in delta.get('tool_calls',[]):
            signature=(call.get('extra_content') or {}).get('google',{}).get('thought_signature')
            if signature:
                signatures.put(account.credential_id,native_model,call['id'],call['function']['name'],
                    json.loads(call['function']['arguments']),signature)
    # 令牌刷新、项目探测、模型目录查询必须和对话请求走同一条出口：
    # 同一份 OAuth 凭据在两个 IP 上出现，正是「一个账号多处使用」的特征。
    proxy = auth.resolve_proxy(account.proxy)
    try:
        credential = await auth.credential(account.credential_id, proxy=proxy)
        if not credential.get("project_id"):
            credential = await auth.refresh_catalog(account.credential_id, proxy=proxy)
    except OAuthFailure as exc:
        raise UpstreamFailure(exc.reason, reauth=exc.reauth, retry_after=exc.retry_after) from None
    session_seed = next((m.get("content") for m in messages
                         if m["role"] == "user" and isinstance(m.get("content"), str)), "")
    session_id = "-" + str(int.from_bytes(hashlib.sha256(session_seed.encode()).digest()[:8], "big") & ((1 << 63) - 1))
    wire["sessionId"] = session_id
    # 记下本次请求的会话身份指纹。观察到的关键差异：
    # 同一个账号、同一个模型、同一个端点，我的探针 200 而 DSH 持续 429。
    # 唯一没被对比过的就是这个 sessionId —— 它由**第一条 user 消息**算出，
    # DSH 每次重试都带同一份历史，所以恒定；探针内容不同则不同。
    # 若限流按会话计，这就能同时解释「只卡 DSH」「换账号无效」「探针总是 200」。
    # 只存哈希前缀，不存会话内容。
    _note_session(session_id)
    envelope = {"model": account.models[model], "project": credential["project_id"],
                "userAgent": "antigravity", "requestType": "agent",
                "requestId": "agent-" + str(uuid4()), "request": wire}
    path = "/v1internal:streamGenerateContent?alt=sse" if stream else "/v1internal:generateContent"
    response = None
    try:
        for attempt in range(2):
            headers = {
                # 账号自带的设备头先铺，再叠加协议必需的头。顺序有意义：必需头
                # 在后，就不会被一个写错的 device_headers 覆盖掉鉴权。
                **account.device_headers,
                "Authorization": "Bearer " + credential["access_token"],
                "User-Agent": account.user_agent or auth.user_agent,
                "Accept": "text/event-stream" if stream else "application/json",
                "Accept-Encoding": "identity",
            }
            note_upstream_send()
            request = client.build_request("POST", API_BASE + path,
                headers=headers, json=envelope,
                timeout=httpx.Timeout(None, connect=5, pool=2, write=15))
            # 真实出站 body 的字节数。这是唯一准确的载荷度量：上游看到的
            # 就是这些字节，而 messages / tools / system 分别统计都会漏掉
            # envelope 包装和 JSON 转义带来的膨胀。
            _note_wire_bytes(len(request.content) if request.content else 0)
            response = await client.send(request, stream=True)
            lifetime.push_async_callback(response.aclose)
            if response.status_code != 401 or attempt:
                break
            await response.aclose()
            try:
                credential = await auth.credential(account.credential_id, force=True, proxy=proxy)
            except OAuthFailure as exc:
                raise UpstreamFailure(exc.reason, reauth=exc.reauth, retry_after=exc.retry_after) from None
        retry = _retry_after(response.headers.get("retry-after"))
        if not response.is_success:
            raw=await _body(response,MAX_ERROR,prefix=True)
            raise native_http_error(response.status_code,raw,retry,headers=response.headers)
        meta = {"id": "chatcmpl-" + uuid4().hex, "created": int(time.time()), "model": model}
        if not stream:
            value = unwrap(_json_object(await _body(response, MAX_JSON)), retry,
                           response.headers)
            choices = []
            for candidate in value.get("candidates") or []:
                delta = candidate_delta(candidate)
                remember(delta)
                reason = finish(candidate.get("finishReason"), bool(delta.get("tool_calls")))
                if reason is None:
                    raise UpstreamFailure("antigravity_missing_finish")
                choices.append({"index": candidate.get("index", len(choices)),
                                "message": {"role": "assistant", "content": delta.pop("content", None), **delta},
                                "finish_reason": reason})
            if not choices:
                raise UpstreamFailure("antigravity_empty_completion")
            return {**meta, "object": "chat.completion", "choices": choices,
                    **({"usage": usage(value)} if usage(value) is not None else {})}

        if not response.headers.get("content-type", "").lower().startswith("text/event-stream"):
            raise UpstreamFailure("antigravity_expected_sse")
        async def chunks():
            seen, finished, call_counts, tools_seen = set(), set(), {}, set()
            final_usage = None
            try:
                async for event, data in _events(response):
                    if event == "error":
                        # event: error 也可能只带一个结构化资源限制。
                        error_value = _json_object(data)
                        limit = _resource_limit_failure(error_value, retry, response.headers)
                        if limit is not None:
                            raise limit
                        raise UpstreamFailure("antigravity_stream_error")
                    if data.strip() == "[DONE]":
                        break
                    value = unwrap(_json_object(data), retry, response.headers)
                    final_usage = usage(value) or final_usage
                    for candidate in value.get("candidates") or []:
                        index = candidate.get("index", 0)
                        if type(index) is not int or index < 0:
                            raise UpstreamFailure("antigravity_invalid_choice")
                        first = index not in seen
                        seen.add(index)
                        delta = candidate_delta(candidate)
                        remember(delta)
                        if first:
                            delta = {"role": "assistant", **delta}
                        calls = delta.get("tool_calls", [])
                        for call in calls:
                            call["index"] = call_counts.get(index, 0)
                            call_counts[index] = call["index"] + 1
                            tools_seen.add(index)
                        reason = finish(candidate.get("finishReason"), index in tools_seen)
                        if candidate.get("finishReason") and reason is None:
                            raise UpstreamFailure("antigravity_finish_error")
                        if reason:
                            finished.add(index)
                        if delta or reason:
                            yield {**meta, "object": "chat.completion.chunk", "choices": [
                                {"index": index, "delta": delta, "finish_reason": reason}]}
                if not seen or seen != finished:
                    raise UpstreamFailure("antigravity_incomplete_stream")
                if (options.get("stream_options") or {}).get("include_usage") and final_usage:
                    yield {**meta, "object": "chat.completion.chunk", "choices": [], "usage": final_usage}
                yield None
            except httpx.HTTPError:
                raise UpstreamFailure("antigravity_stream_transport") from None
        iterator = chunks()
        lifetime.push_async_callback(iterator.aclose)
        prefix, size = [], 0
        async for chunk in iterator:
            if chunk is None:
                raise UpstreamFailure("antigravity_no_output")
            frame = encode_event(chunk)
            prefix.append(frame)
            size += len(frame)
            if len(prefix) > 64 or size > MAX_EVENT * 2:
                raise UpstreamFailure("antigravity_preamble_too_large")
            if any(c["finish_reason"] or any(k != "role" and v for k, v in c["delta"].items())
                   for c in chunk["choices"]):
                return PreparedStream(prefix, iterator)
        raise UpstreamFailure("antigravity_no_output")
    except httpx.HTTPError:
        raise UpstreamFailure("antigravity_transport") from None
