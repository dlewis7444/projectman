"""The loopback forwarder strips fields OpenCode Go rejects."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

from strict_chat_proxy import (
    _SseRewriter, ensure_strict_chat_proxy, sanitize_sse_chunk,
    stop_strict_chat_proxies, strip_chat_messages,
)


def test_sanitize_rewrites_null_usage_detail_numbers():
    """BINDING: grok parses the usage-detail counters as REQUIRED u32 (its
    own API always sends numbers), so a gateway that emits ``null`` there
    (OpenCode Go GLM adapter) kills every streamed turn with a serialization
    error (2026-10-27). The rewriter must turn those nulls into 0."""
    raw = b'data: {"id":"x","choices":[],"usage":{"prompt_tokens":13,"prompt_tokens_details":{"cached_tokens":0,"audio_tokens":null},"completion_tokens_details":{"reasoning_tokens":18,"accepted_prediction_tokens":null,"rejected_prediction_tokens":null}}}'
    out = json.loads(sanitize_sse_chunk(raw).split(b': ', 1)[1])
    usage = out['usage']
    assert usage['prompt_tokens_details']['audio_tokens'] == 0
    assert usage['prompt_tokens_details']['cached_tokens'] == 0
    assert usage['completion_tokens_details']['reasoning_tokens'] == 18
    assert usage['completion_tokens_details']['accepted_prediction_tokens'] == 0
    assert usage['completion_tokens_details']['rejected_prediction_tokens'] == 0
    assert usage['prompt_tokens'] == 13


def test_sanitize_leaves_everything_else_byte_identical():
    real_nulls = [
        b'data: {"choices":[{"index":0,"finish_reason":null,"delta":{"content":"hi"}}],"usage":null}',
        b'data: {"choices":[{"index":0,"delta":{"content":"hi","logprobs":null}}]}',
        b'data: {"usage":{"prompt_tokens_details":{"cached_tokens":5,"audio_tokens":2}}}',
        b'data: {"usage":{"completion_tokens_details":{"reasoning_tokens":7}}}',
        b'data: [DONE]',
        b'not json at all',
    ]
    for raw in real_nulls:
        assert sanitize_sse_chunk(raw) == raw, raw
    # a bare (non-SSE) JSON body is still rewritten: the same sanitizer
    # covers non-streaming chat completions.
    bare = b'{"usage":{"prompt_tokens_details":{"audio_tokens":null}}}'
    assert sanitize_sse_chunk(bare) == \
        b'{"usage":{"prompt_tokens_details":{"audio_tokens":0}}}'


def test_sse_rewriter_handles_chunked_and_split_lines():
    """Bytes arriving in awkward splits must reassemble into full lines
    before rewriting; the output stream stays valid SSE framing."""
    payload = b'data: {"usage":{"prompt_tokens_details":{"audio_tokens":null,"cached_tokens":0}}}\n'
    rewriter = _SseRewriter()
    out = b''.join(rewriter.feed(payload[:20]))
    out += b''.join(rewriter.feed(payload[20:60]))
    out += b''.join(rewriter.feed(payload[60:]))
    out += b''.join(rewriter.flush())
    assert out.endswith(b'\n')
    assert b'"audio_tokens":0' in out
    # split INSIDE the null token itself
    rewriter2 = _SseRewriter()
    cut = payload.find(b'null') + 2
    out2 = b''.join(rewriter2.feed(payload[:cut]))
    out2 += b''.join(rewriter2.feed(payload[cut:]))
    out2 += b''.join(rewriter2.flush())
    assert b'"audio_tokens":0' in out2


def test_strip_removes_rejected_message_fields_only():
    raw = json.dumps({
        'model': 'kimi-k3',
        'messages': [
            {'role': 'user', 'content': 'hi'},
            {'role': 'assistant', 'content': 'ok', 'model_id': 'kimi-k3',
             'reasoning_content': 'think', 'tool_calls': [{'id': '1'}]},
        ],
    }).encode()
    out = json.loads(strip_chat_messages(raw))
    assert 'model_id' not in out['messages'][1]
    assert 'reasoning_content' not in out['messages'][1]
    assert out['messages'][1]['tool_calls'] == [{'id': '1'}]
    assert out['messages'][0] == {'role': 'user', 'content': 'hi'}
    assert out['model'] == 'kimi-k3'


def test_proxy_forwards_a_stripped_chat_body():
    seen = {}

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            body = self.rfile.read(length)
            seen['path'] = self.path
            seen['body'] = json.loads(body)
            seen['session'] = self.headers.get('x-opencode-session')
            seen['auth'] = self.headers.get('Authorization')
            payload = b'{"ok":true}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
    port = upstream.server_address[1]
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    try:
        local = ensure_strict_chat_proxy(f'http://127.0.0.1:{port}/v1')
        body = json.dumps({
            'model': 'beam-free',
            'messages': [
                {'role': 'assistant', 'content': 'explored', 'model_id': 'beam-free'},
            ],
        }).encode()
        req = Request(
            local + '/chat/completions', data=body, method='POST',
            headers={
                'Content-Type': 'application/json',
                'Authorization': 'Bearer secret',
                'x-opencode-session': 'ses-test',
            })
        with urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read()) == {'ok': True}
        assert seen['path'] == '/v1/chat/completions'
        assert 'model_id' not in seen['body']['messages'][0]
        assert seen['body']['messages'][0]['content'] == 'explored'
        assert seen['session'] == 'ses-test'
        assert seen['auth'] == 'Bearer secret'
    finally:
        stop_strict_chat_proxies()
        upstream.shutdown()
        upstream.server_close()
