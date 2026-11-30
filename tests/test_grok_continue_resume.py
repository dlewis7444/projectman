"""Native grok continue resumes the last prompt-history session.

``grok -c`` sorts by ``last_active_at``. A process that loaded an older
session and then started a new one finalizes the old session last, so the
next ``-c`` reopens it. ``prompt_history.jsonl`` is appended only for a real
user prompt and is the continue key for local native grok.
"""
import json
import os
from types import SimpleNamespace

from settings import Settings
from harnesses import (
    GrokAdapter,
    build_continue_wrapper,
    last_prompt_history_session_id,
    resolve_native_grok_continue,
)

SID_OLD = '01a163f4-1111-7111-8111-111111111111'
SID_NEW = '01a1840c-2222-7222-8222-222222222222'
SID_GONE = '01a1841d-3333-7333-8333-333333333333'


def _home_with_history(tmp_path, cwd, lines, *, session_dirs=()):
    import urllib.parse
    encoded = urllib.parse.quote(os.path.abspath(cwd), safe='')
    base = tmp_path / 'sessions' / encoded
    base.mkdir(parents=True)
    (base / 'prompt_history.jsonl').write_text(
        ''.join(json.dumps(row) + '\n' for row in lines),
        encoding='utf-8',
    )
    for sid in session_dirs:
        (base / sid).mkdir()
    return str(tmp_path)


def _row(sid, prompt='hello'):
    return {
        'timestamp': '2026-10-28T20:00:00Z',
        'session_id': sid,
        'prompt': prompt,
        'is_bash': False,
    }


def _proj(path='/p'):
    return SimpleNamespace(path=path)


def _use_home(monkeypatch, home):
    monkeypatch.setattr('harnesses.native_grok_home', lambda: home)


def test_last_prompt_id_skips_a_partial_trailing_line(tmp_path):
    path = tmp_path / 'prompt_history.jsonl'
    path.write_bytes(
        (json.dumps(_row(SID_OLD)) + '\n').encode()
        + b'{"session_id":"' + SID_NEW.encode() + b'"'
    )
    assert last_prompt_history_session_id(str(path)) == SID_OLD


def test_resolve_resumes_latest_prompt_when_dir_exists(tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(
        tmp_path, cwd,
        [_row(SID_OLD, 'old'), _row(SID_NEW, 'new')],
        session_dirs=(SID_OLD, SID_NEW),
    )
    assert resolve_native_grok_continue(cwd, grok_home=home) == ('resume', SID_NEW)


def test_resolve_missing_dir_is_fresh_not_continue(tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(tmp_path, cwd, [_row(SID_GONE)], session_dirs=())
    assert resolve_native_grok_continue(cwd, grok_home=home) == ('fresh', None)


def test_resolve_no_history_keeps_continue(tmp_path):
    assert resolve_native_grok_continue('/proj/empty', grok_home=str(tmp_path)) == (
        'continue', None)


def test_spawn_continue_uses_resume_not_c(monkeypatch, tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(
        tmp_path, cwd, [_row(SID_OLD), _row(SID_NEW)],
        session_dirs=(SID_NEW,),
    )
    _use_home(monkeypatch, home)
    plan = GrokAdapter().spawn_plan(Settings(), _proj(cwd), 'continue')
    assert plan.env is None
    assert plan.argv == build_continue_wrapper(
        ['grok', '-r', SID_NEW], ['grok'], fallback=True)
    assert ' -c' not in plan.argv[-1]


def test_spawn_continue_model_pin_on_both_halves(monkeypatch, tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(
        tmp_path, cwd, [_row(SID_NEW)], session_dirs=(SID_NEW,))
    _use_home(monkeypatch, home)
    settings = Settings(model_pins={cwd: 'pool-qwen'})
    plan = GrokAdapter().spawn_plan(settings, _proj(cwd), 'continue')
    assert plan.argv == build_continue_wrapper(
        ['grok', '-m', 'pool-qwen', '-r', SID_NEW],
        ['grok', '-m', 'pool-qwen'],
        fallback=True,
    )


def test_spawn_stale_history_starts_fresh(monkeypatch, tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(tmp_path, cwd, [_row(SID_GONE)])
    _use_home(monkeypatch, home)
    plan = GrokAdapter().spawn_plan(Settings(), _proj(cwd), 'continue')
    assert plan.argv == ['grok']


def test_custom_provider_stays_on_c_even_with_native_history(monkeypatch, tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(
        tmp_path, cwd, [_row(SID_NEW)], session_dirs=(SID_NEW,))
    _use_home(monkeypatch, home)
    settings = Settings(
        providers={'ollama': {
            'name': 'Ollama',
            'base_url': 'http://localhost:11434',
            'api_key': 'secret-key',
            'models': ['qwen3.5:cloud'],
        }},
        provider_defaults={'grok': 'ollama'},
    )
    plan = GrokAdapter().spawn_plan(settings, _proj(cwd), 'continue')
    assert 'GROK_HOME' in plan.env
    assert ' -r ' not in plan.argv[-1]
    assert 'grok -m qwen3.5:cloud -c' in plan.argv[-1]


def test_remote_project_stays_on_c(monkeypatch, tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(
        tmp_path, cwd, [_row(SID_NEW)], session_dirs=(SID_NEW,))
    _use_home(monkeypatch, home)
    project = SimpleNamespace(
        path=cwd, host_id='other', remote_cwd='/remote/lab', name='lab')
    plan = GrokAdapter().spawn_plan(Settings(), project, 'continue')
    assert 'grok -c' in plan.argv[-1]
    assert ' -r ' not in plan.argv[-1]


def test_unusable_provider_falls_back_to_native_resume(monkeypatch, tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(
        tmp_path, cwd, [_row(SID_NEW)], session_dirs=(SID_NEW,))
    _use_home(monkeypatch, home)
    settings = Settings(
        providers={'p': {'name': 'P', 'base_url': '', 'api_key': '',
                         'models': ['m']}},
        provider_defaults={'grok': 'p'},
    )
    plan = GrokAdapter().spawn_plan(settings, _proj(cwd), 'continue')
    assert plan.env is None
    assert plan.fallback_reason is not None
    # The provider is unusable so the env is native, but model resolution
    # still names the catalog id. Continue must resume, not grok -c.
    assert plan.argv == build_continue_wrapper(
        ['grok', '-m', 'm', '-r', SID_NEW],
        ['grok', '-m', 'm'],
        fallback=True)


def test_empty_catalog_provider_continues_like_native(monkeypatch, tmp_path):
    """No models is an unusable provider too (no BYOK blocks): the env is
    native, so continue follows the native split — resume, not grok -c."""
    cwd = '/proj/lab'
    home = _home_with_history(
        tmp_path, cwd, [_row(SID_NEW)], session_dirs=(SID_NEW,))
    _use_home(monkeypatch, home)
    settings = Settings(
        providers={'p': {'name': 'P', 'base_url': 'http://x/v1', 'api_key': '',
                         'models': []}},
        provider_defaults={'grok': 'p'},
    )
    plan = GrokAdapter().spawn_plan(settings, _proj(cwd), 'continue')
    assert plan.env is None
    assert 'no models' in plan.fallback_reason
    assert plan.argv == build_continue_wrapper(
        ['grok', '-r', SID_NEW], ['grok'], fallback=True)


def test_zellij_continue_resumes_prompt_history(monkeypatch, tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(
        tmp_path, cwd, [_row(SID_NEW)], session_dirs=(SID_NEW,))
    _use_home(monkeypatch, home)
    cmd = GrokAdapter().zellij_continue_command(Settings(), _proj(cwd))
    assert cmd == f'grok -r {SID_NEW} || grok'


def test_zellij_stale_history_is_fresh_command(monkeypatch, tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(tmp_path, cwd, [_row(SID_GONE)])
    _use_home(monkeypatch, home)
    cmd = GrokAdapter().zellij_continue_command(Settings(), _proj(cwd))
    assert cmd == 'grok'


def test_binary_override_on_resume_wrapper(monkeypatch, tmp_path):
    cwd = '/proj/lab'
    home = _home_with_history(
        tmp_path, cwd, [_row(SID_NEW)], session_dirs=(SID_NEW,))
    _use_home(monkeypatch, home)
    settings = Settings(harnesses={'grok': {'binary': '/opt/grok'}})
    plan = GrokAdapter().spawn_plan(settings, _proj(cwd), 'continue')
    assert plan.argv == build_continue_wrapper(
        ['/opt/grok', '-r', SID_NEW], ['/opt/grok'], fallback=True)
