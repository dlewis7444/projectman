"""Unit tests for the provider model-reachability probe (models.py).

``list_provider_models`` is the advisory ping the provider editor runs (off the
main loop) to mark an added model green/amber. It tries an Anthropic-compatible
``/v1/models`` first, then Ollama's ``/api/tags``, normalizes a trailing
``[1m]``, and returns ``None`` on any failure. These mock ``urllib.urlopen`` so
the probe is exercised without a live endpoint.
"""
import io

from models import list_provider_models, normalize_model_id, probe_provider_models


class _FakeResp:
    """A stand-in for the object urllib.request.urlopen returns: a context
    manager whose read() yields the given bytes."""
    def __init__(self, payload_bytes):
        self._buf = io.BytesIO(payload_bytes)

    def __enter__(self):
        return self._buf

    def __exit__(self, *exc):
        return False


def _patch_open(monkeypatch, dispatch):
    """Install a fake urlopen whose behavior is chosen by the URL.

    ``dispatch`` maps a URL substring → either bytes (a 200 response body) or an
    Exception instance/class to raise. A URL matching no key raises AssertionError
    so a misrouted call is loud rather than silent.
    """
    def fake_urlopen(req, timeout=None):
        url = req.get_full_url() if hasattr(req, 'get_full_url') else str(req)
        for needle, outcome in dispatch.items():
            if needle in url:
                if isinstance(outcome, type) and issubclass(outcome, BaseException):
                    raise outcome(needle)
                if isinstance(outcome, BaseException):
                    raise outcome
                return _FakeResp(outcome)
        raise AssertionError(f'unexpected urlopen URL: {url}')

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)


# --- normalize_model_id / 1m helpers -----------------------------------------

def test_normalize_model_id_strips_1m():
    assert normalize_model_id('glm-5.2:cloud[1m]') == 'glm-5.2:cloud'


def test_normalize_model_id_passes_through_non_1m():
    assert normalize_model_id('claude-opus-4-8') == 'claude-opus-4-8'
    assert normalize_model_id('') == ''


def test_1m_suffix_helpers():
    from models import is_1m_model_id, with_1m_suffix, without_1m_suffix
    assert is_1m_model_id('m[1m]') is True
    assert is_1m_model_id('m') is False
    assert with_1m_suffix('m') == 'm[1m]'
    assert with_1m_suffix('m[1m]') == 'm[1m]'
    assert without_1m_suffix('m[1m]') == 'm'
    assert without_1m_suffix('m') == 'm'


# --- /v1/models (Anthropic-compatible) ---------------------------------------

def test_probe_names_its_user_agent(monkeypatch):
    """opencode.ai 403s the default Python-urllib agent (Cloudflare 1010)."""
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen['ua'] = req.get_header('User-agent')
        return _FakeResp(b'{"data":[{"id":"kimi-k3"}]}')

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    offered = list_provider_models(
        {'base_url': 'https://opencode.ai/inference/go', 'api_key': 'k'})
    assert offered == {'kimi-k3'}
    assert seen['ua'] == 'ProjectMan'


def test_v1_models_anthropic(monkeypatch):
    body = b'{"data":[{"id":"claude-opus-4-8"},{"id":"claude-sonnet-4-6"}]}'
    _patch_open(monkeypatch, {'/v1/models': body})
    offered = list_provider_models(
        {'base_url': 'http://x', 'api_key': 'k', 'models': []})
    assert offered == {'claude-opus-4-8', 'claude-sonnet-4-6'}


# --- /api/tags (Ollama) fallback ---------------------------------------------

def test_api_tags_fallback_when_v1_models_fails(monkeypatch):
    from urllib.error import URLError
    _patch_open(monkeypatch,
                {'/v1/models': URLError, '/api/tags': b'{"models":[{"name":"glm-5.2:cloud"}]}'})
    offered = list_provider_models(
        {'base_url': 'http://localhost:11434', 'api_key': '', 'models': []})
    assert offered == {'glm-5.2:cloud'}


def test_api_tags_strips_1m_from_returned_names(monkeypatch):
    from urllib.error import URLError
    _patch_open(monkeypatch,
                {'/v1/models': URLError,
                 '/api/tags': b'{"models":[{"name":"glm-5.2:cloud[1m]"}]}'})
    offered = list_provider_models(
        {'base_url': 'http://x', 'api_key': '', 'models': []})
    # Normalized so a probe comparing the user's 'glm-5.2:cloud[1m]' doesn't
    # false-negative.
    assert offered == {'glm-5.2:cloud'}
    assert 'glm-5.2:cloud[1m]' not in offered


# --- failure → None ----------------------------------------------------------

def test_both_endpoints_fail_returns_none(monkeypatch):
    from urllib.error import URLError
    _patch_open(monkeypatch, {'/v1/models': URLError, '/api/tags': URLError})
    assert list_provider_models(
        {'base_url': 'http://x', 'api_key': '', 'models': []}) is None


def test_v1_models_empty_data_falls_through_to_tags(monkeypatch):
    from urllib.error import URLError
    # /v1/models returns a valid but empty data list → not a hit → fall through.
    _patch_open(monkeypatch,
                {'/v1/models': b'{"data":[]}',
                 '/api/tags': b'{"models":[{"name":"kimi"}]}'})
    offered = list_provider_models(
        {'base_url': 'http://x', 'api_key': '', 'models': []})
    assert offered == {'kimi'}


# --- bad provider shape → None (no network attempted) ------------------------

def test_versioned_openai_base_lists_models_without_extra_v1(monkeypatch):
    """Z.AI's coding root already ends in /v4. The catalog is /models."""
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append((
            req.full_url,
            req.get_header('Authorization'),
            req.get_header('X-api-key'),
            req.get_header('User-agent'),
        ))
        return _FakeResp(
            b'{"object":"list","data":[{"id":"glm-5.4"},{"id":"glm-5.3"}]}')

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    offered = list_provider_models({
        'base_url': 'https://api.z.ai/api/coding/paas/v4/',
        'api_key': 'secret-key',
    })
    assert offered == {'glm-5.4', 'glm-5.3'}
    assert seen == [(
        'https://api.z.ai/api/coding/paas/v4/models',
        'Bearer secret-key',
        'secret-key',
        'ProjectMan',
    )]


def test_versioned_models_404_falls_through_to_v1(monkeypatch):
    from urllib.error import HTTPError

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        if url.endswith('/v4/models'):
            raise HTTPError(url, 404, 'missing', hdrs=None, fp=io.BytesIO(b''))
        if url.endswith('/v1/models'):
            return _FakeResp(b'{"data":[{"id":"glm-5.4"}]}')
        raise AssertionError(url)

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    offered = list_provider_models({
        'base_url': 'https://api.z.ai/api/coding/paas/v4',
        'api_key': 'k',
    })
    assert offered == {'glm-5.4'}


def test_responses_catalog_reads_slug(monkeypatch):
    def fake_urlopen(req, timeout=None):
        assert req.full_url == 'https://api.z.ai/api/v1/models'
        return _FakeResp(b'{"models":[{"slug":"glm-5.4"},{"slug":"glm-5.3"}]}')

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    offered = list_provider_models({
        'base_url': 'https://api.z.ai/api/v1',
        'api_key': 'k',
    })
    assert offered == {'glm-5.4', 'glm-5.3'}


def test_probe_reports_rejected_api_key(monkeypatch):
    from urllib.error import HTTPError

    def fake_urlopen(req, timeout=None):
        raise HTTPError(req.full_url, 401, 'no', hdrs=None, fp=io.BytesIO(b'{}'))

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    ids, reason = probe_provider_models({
        'base_url': 'https://api.z.ai/api/coding/paas/v4',
        'api_key': 'nope',
    })
    assert ids is None
    assert reason == 'the API key was rejected'


def test_probe_does_not_retry_a_dead_host(monkeypatch):
    import socket
    import urllib.error
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        raise urllib.error.URLError(socket.timeout('timed out'))

    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    ids, reason = probe_provider_models({
        'base_url': 'https://api.z.ai/api/coding/paas/v4',
        'api_key': 'k',
    })
    assert ids is None
    assert reason == 'the server did not answer in time'
    assert calls == ['https://api.z.ai/api/coding/paas/v4/models']


def test_missing_base_url_returns_none(monkeypatch):
    # If a request were made, AssertionError would fire — proving none was.
    def fake_urlopen(*a, **k):
        raise AssertionError('urlopen should not be called')
    monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
    assert list_provider_models({'base_url': '', 'api_key': ''}) is None
    assert list_provider_models(None) is None
    assert list_provider_models('not a dict') is None