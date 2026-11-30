"""Local forwarder that strips fields OpenCode Go rejects.

Grok's chat-completions backend puts ``model_id`` on earlier assistant
messages. Go's upstream answers 400 ``unsupported_parameter`` for that
field (and for ``reasoning_content`` / ``reasoning``). Nothing in Grok's
model config turns the field off, so ProjectMan points those models at
127.0.0.1 and this forwarder removes the fields before the bytes leave
the machine. The upstream URL is fixed when the listener starts. Callers
cannot choose a different host.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

# Fields Grok emits that a strict OpenAI chat-completions gateway refuses.
_STRIP_MESSAGE_FIELDS = ('model_id', 'reasoning_content', 'reasoning')

# Numeric usage-detail fields Grok parses as REQUIRED u32 (its own xAI API
# always sends numbers there), which OpenCode Go's GLM adapter emits as
# ``null`` (audio/prediction counters don't exist upstream). Grok answers
# every such turn with ``Couldn't read the response: serialization error:
# invalid type: null, expected u32`` (2026-10-27, field-marshall-builder).
# The forwarder rewrites those nulls to 0 so the bytes grok parses are
# xAI-shaped. Absent keys are left absent (grok tolerates missing, not null).
_USAGE_DETAIL_NUMBERS = (
    'cached_tokens', 'audio_tokens',
    'reasoning_tokens', 'accepted_prediction_tokens',
    'rejected_prediction_tokens',
)
_USAGE_KEY = 'usage'

_lock = threading.Lock()
_servers = {}  # upstream base -> (httpd, local base url)


def strip_chat_messages(raw, fields=None):
    """Return ``raw`` with ``fields`` removed from each chat message.

    ``fields`` defaults to the strict-chat set. Non-JSON bodies and bodies
    without a ``messages`` list pass through unchanged. A body that had
    nothing to remove is returned as the same object.
    """
    if fields is None:
        fields = _STRIP_MESSAGE_FIELDS
    if not isinstance(raw, (bytes, bytearray)) or not fields:
        return raw
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        return raw
    if not isinstance(payload, dict):
        return raw
    messages = payload.get('messages')
    if not isinstance(messages, list):
        return raw
    changed = False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        for key in fields:
            if key in msg:
                msg.pop(key, None)
                changed = True
    if not changed:
        return raw
    return json.dumps(payload, separators=(',', ':')).encode('utf-8')


def _sanitize_usage_details(payload):
    """Return ``payload`` (dict) with null usage-detail numbers rewritten to 0.

    Targets ONLY ``payload['usage']['prompt_tokens_details' /
    'completion_tokens_details']`` members in ``_USAGE_DETAIL_NUMBERS``:
    ``None`` becomes ``0``; everything else (real numbers, absent keys,
    unknown keys, non-dict shapes) is untouched. Returns the input object
    unchanged when there was nothing to rewrite.
    """
    if not isinstance(payload, dict):
        return payload
    usage = payload.get(_USAGE_KEY)
    if not isinstance(usage, dict):
        return payload
    changed = False
    for section in ('prompt_tokens_details', 'completion_tokens_details'):
        details = usage.get(section)
        if not isinstance(details, dict):
            continue
        for key in _USAGE_DETAIL_NUMBERS:
            if details.get(key, 0) is None:
                details[key] = 0
                changed = True
    return payload if changed else None


def sanitize_sse_chunk(chunk):
    """Return ``chunk`` (bytes) with null usage-detail numbers rewritten.

    Handles one complete SSE ``data: `` line's payload (or a bare JSON body).
    Anything that does not parse as a JSON object — including SSE comments,
    ``[DONE]``, and non-chat shapes — passes through unchanged, byte-for-byte.
    Non-dict payloads and usage-less payloads pass through unchanged.
    """
    if not isinstance(chunk, (bytes, bytearray)) or not chunk:
        return chunk
    line = bytes(chunk)
    prefix = b''
    text = line
    if text.startswith(b'data:'):
        prefix = b'data:'
        text = text[len(prefix):]
    if text.startswith(b' '):
        prefix += b' '
        text = text[1:]
    try:
        payload = json.loads(text)
    except (ValueError, UnicodeError):
        return line
    if _sanitize_usage_details(payload) is None:
        return line
    return prefix + json.dumps(payload, separators=(',', ':')).encode('utf-8')


class _SseRewriter:
    """Incremental SSE line rewriter (response direction).

    Buffers bytes until each newline, rewrites complete ``data:`` lines
    through :func:`sanitize_sse_chunk`, and passes everything else through
    unchanged. A line longer than ``_MAX_LINE`` flushes untouched (defensive
    against a gateway that puts the whole body on one line). Usage: feed
    ``feed(chunk)`` → iterable of out bytes; call ``flush()`` at EOF.
    """

    _MAX_LINE = 16 * 1024 * 1024

    def __init__(self):
        self._buf = b''

    def feed(self, chunk):
        if not chunk:
            return
        self._buf += chunk
        while True:
            idx = self._buf.find(b'\n')
            if idx < 0:
                break
            line = self._buf[:idx + 1]
            self._buf = self._buf[idx + 1:]
            yield self._rewrite_line(line)

    def flush(self):
        rest, self._buf = self._buf, b''
        if rest:
            yield self._rewrite_line(rest)

    def _rewrite_line(self, line):
        if len(line) > self._MAX_LINE:
            return line
        stripped = line.rstrip(b'\r\n')
        eol = line[len(stripped):]
        return sanitize_sse_chunk(stripped) + eol


def _forward_url(upstream, path):
    """Map a Grok ``/v1/...`` request onto ``upstream`` (which already ends
    in ``/v1``)."""
    base = upstream.rstrip('/')
    path = path or '/'
    if path.startswith('/v1/') or path == '/v1':
        return base + path[len('/v1'):]
    if path.startswith('/'):
        return base + path
    return base + '/' + path


def _copy_request_headers(source):
    """Headers the upstream needs. Hop-by-hop and length are rebuilt."""
    skip = {'host', 'content-length', 'connection', 'transfer-encoding'}
    headers = {}
    for key, value in source.items():
        if key.lower() in skip:
            continue
        headers[key] = value
    return headers


class _ProxyHandler(BaseHTTPRequestHandler):
    """One request. ``upstream`` is set on the class by the listener."""

    upstream = ''
    strip_fields = _STRIP_MESSAGE_FIELDS
    protocol_version = 'HTTP/1.0'

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        self._forward(b'')

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length else b''
        if (self.path or '').split('?', 1)[0].rstrip('/').endswith('/chat/completions'):
            body = strip_chat_messages(body, self.strip_fields)
        self._forward(body)

    def _forward(self, body):
        url = _forward_url(self.upstream, self.path)
        headers = _copy_request_headers(self.headers)
        req = Request(url, data=body if body else None, headers=headers,
                      method=self.command)
        try:
            resp = urlopen(req, timeout=600)
        except HTTPError as err:
            resp = err
        except Exception:
            msg = b'upstream unavailable\n'
            self.send_response(502)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', str(len(msg)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(msg)
            return
        # Response sanitization: grok requires the numeric usage-detail
        # counters (audio_tokens & friends) to be numbers; some gateway
        # adapters emit null there. See _USAGE_DETAIL_NUMBERS.
        sse = _SseRewriter()
        try:
            status = getattr(resp, 'status', None) or resp.getcode()
            self.send_response(status)
            for key, value in resp.headers.items():
                if key.lower() in ('transfer-encoding', 'connection', 'content-length'):
                    continue
                self.send_header(key, value)
            self.send_header('Connection', 'close')
            self.end_headers()
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                for out in sse.feed(chunk):
                    self.wfile.write(out)
                self.wfile.flush()
            for out in sse.flush():
                self.wfile.write(out)
            self.wfile.flush()
        finally:
            resp.close()


def ensure_strict_chat_proxy(upstream, fields=None):
    """Return ``http://127.0.0.1:<port>/v1`` forwarding to ``upstream``.

    One listener per upstream and strip-list for the life of the process.
    Binds loopback only. ``fields`` defaults to the strict-chat set.
    """
    if not isinstance(upstream, str) or not upstream.strip():
        raise ValueError('upstream required')
    if fields is None:
        fields = _STRIP_MESSAGE_FIELDS
    field_key = tuple(f for f in fields if isinstance(f, str) and f)
    key = (upstream.rstrip('/'), field_key)
    with _lock:
        running = _servers.get(key)
        if running is not None:
            return running[1]
        handler = type(
            'StrictChatHandler',
            (_ProxyHandler,),
            {'upstream': key[0], 'strip_fields': field_key},
        )
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        httpd.daemon_threads = True
        port = httpd.server_address[1]
        thread = threading.Thread(
            target=httpd.serve_forever, name=f'strict-chat-{port}', daemon=True)
        thread.start()
        local = f'http://127.0.0.1:{port}/v1'
        _servers[key] = (httpd, local)
        return local


def stop_strict_chat_proxies():
    """Stop listeners started in this process. Tests call this."""
    with _lock:
        servers = list(_servers.values())
        _servers.clear()
    for httpd, _local in servers:
        httpd.shutdown()
        httpd.server_close()


