import os
import json
import pytest
from settings import Settings, DEFAULT_SETTINGS_PATH


def test_ntfy_publish_url():
    from settings import ntfy_publish_url
    assert ntfy_publish_url('', 'mytopic') == 'https://ntfy.sh/mytopic'
    assert ntfy_publish_url('https://ntfy.example.com/', 'my-topic_1') == (
        'https://ntfy.example.com/my-topic_1')
    assert ntfy_publish_url('https://ntfy.example.com', '') is None
    assert ntfy_publish_url('https://ntfy.example.com', '../etc') is None
    assert ntfy_publish_url('https://ntfy.example.com', 'has space') is None
    assert ntfy_publish_url('ftp://ntfy.example.com', 'abc') is None
    assert ntfy_publish_url('https://user:pw@ntfy.example.com', 'abc') is None
    assert ntfy_publish_url('https://ntfy.example.com/extra', 'abc') is None
    assert ntfy_publish_url('not a url', 'abc') is None


def test_ntfy_server_roundtrip(tmp_path):
    path = str(tmp_path / 'settings.json')
    s = Settings(ntfy_enabled=True, ntfy_server='https://ntfy.example.com',
                 ntfy_topic='labtopic')
    s.save(path)
    loaded = Settings.load(path)
    assert loaded.ntfy_server == 'https://ntfy.example.com'
    assert loaded.ntfy_topic == 'labtopic'
    assert loaded.ntfy_enabled is True


def test_defaults():
    s = Settings()
    assert s.projects_dir == '~/.ProjectMan/projects'
    assert s.ntfy_server == 'https://ntfy.sh'
    assert s.ntfy_topic == ''
    assert s.claude_binary == ''
    assert s.resume_projects is True
    assert 'resume_last_project' not in Settings.__dataclass_fields__
    assert s.font_size == 11
    assert s.scrollback_lines == 10000
    assert s.audible_bell is False
    assert s.multiplexer == 'none'


def test_resolved_projects_dir():
    s = Settings()
    assert s.resolved_projects_dir == os.path.expanduser('~/.ProjectMan/projects')


def test_resolved_claude_binary_empty():
    s = Settings()
    assert s.resolved_claude_binary == 'claude'


def test_resolved_claude_binary_whitespace():
    s = Settings(claude_binary='   ')
    assert s.resolved_claude_binary == 'claude'


def test_resolved_claude_binary_set():
    s = Settings(claude_binary='/usr/local/bin/claude')
    assert s.resolved_claude_binary == '/usr/local/bin/claude'


def test_load_missing_file(tmp_path):
    path = str(tmp_path / 'nonexistent.json')
    s = Settings.load(path)
    assert s.font_size == 11  # defaults returned


def test_load_missing_file_persists_defaults(tmp_path):
    """BINDING (FB-7 / power #2): a genuine first run (no settings.json) WRITES
    the defaults so the file exists from launch one. Reverting the first-run
    write (return cls() without save) leaves the file absent and FAILS this."""
    import json
    path = tmp_path / 'settings.json'
    assert not path.exists()
    s = Settings.load(str(path))
    assert path.exists()                 # the file was created
    data = json.loads(path.read_text())
    # The persisted content is the full defaults (round-trips to the same obj).
    assert data['font_size'] == 11
    assert data['provider_defaults'] == {}
    # Old-app interop mirror: model_default persists as a COPY of claude's
    # default only (never an independent source of truth).
    assert data['model_default'] == ''
    assert Settings.load(str(path)).font_size == s.font_size


def test_load_corrupt_json_does_not_overwrite(tmp_path):
    """A corrupt file is NEVER overwritten on load (recovery preserved) — only a
    GENUINELY ABSENT file triggers the first-run write."""
    path = tmp_path / 'settings.json'
    path.write_text('not json!')
    s = Settings.load(str(path))
    assert s.font_size == 11             # in-memory defaults on parse error
    assert path.read_text() == 'not json!'   # on-disk file left untouched


def test_load_corrupt_json(tmp_path):
    path = tmp_path / 'settings.json'
    path.write_text('not json!')
    s = Settings.load(str(path))
    assert s.font_size == 11  # defaults on parse error


def test_load_partial_file(tmp_path):
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'font_size': 14}))
    s = Settings.load(str(path))
    assert s.font_size == 14
    assert s.scrollback_lines == 10000  # default for missing field


def test_load_ignores_unknown_keys(tmp_path):
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'font_size': 14, 'unknown_key': 'value'}))
    s = Settings.load(str(path))
    assert s.font_size == 14  # must not raise TypeError


def test_save_and_load_roundtrip(tmp_path):
    path = str(tmp_path / 'settings.json')
    s = Settings(font_size=14, multiplexer='tmux')
    s.save(path)
    s2 = Settings.load(path)
    assert s2.font_size == 14
    assert s2.multiplexer == 'tmux'


def test_save_atomic_no_temp_files(tmp_path):
    path = str(tmp_path / 'settings.json')
    s = Settings()
    s.save(path)
    files = list(tmp_path.iterdir())
    assert len(files) == 1
    assert files[0].name == 'settings.json'


def test_save_creates_directory(tmp_path):
    path = str(tmp_path / 'subdir' / 'settings.json')
    s = Settings()
    s.save(path)
    assert os.path.exists(path)


def test_default_settings_path_constant():
    assert DEFAULT_SETTINGS_PATH == os.path.expanduser('~/.ProjectMan/settings.json')


def test_load_ignores_old_resume_last_project_key(tmp_path):
    """Old settings.json with resume_last_project is silently upgraded."""
    path = tmp_path / 'settings.json'
    path.write_text('{"resume_last_project": false}')
    s = Settings.load(str(path))
    # Old key is ignored; new field uses dataclass default (True)
    assert s.resume_projects is True


def test_paa_defaults():
    s = Settings()
    assert s.paa_enabled is False
    assert s.paa_loop_interval_minutes == 30
    assert s.paa_budget_tokens == 100000
    assert s.paa_budget_used == 0
    assert s.paa_budget_unlimited is False
    assert s.paa_allow_haiku is True
    assert s.paa_autonomy_level == 'suggest'


def test_paa_roundtrip(tmp_path):
    path = str(tmp_path / 'settings.json')
    s = Settings(paa_enabled=True, paa_loop_interval_minutes=15)
    s.save(path)
    s2 = Settings.load(path)
    assert s2.paa_enabled is True
    assert s2.paa_loop_interval_minutes == 15


def test_paa_budget_month_default():
    s = Settings()
    assert s.paa_budget_month == ''


def test_paa_budget_month_roundtrip(tmp_path):
    p = str(tmp_path / 'settings.json')
    s = Settings(paa_budget_month='2026-03')
    s.save(p)
    s2 = Settings.load(p)
    assert s2.paa_budget_month == '2026-03'


# --- Model layer (Claude-Only + provider axis) ----------------------------- #

def _sample_providers():
    return {
        'ollama': {
            'name': 'Ollama',
            'base_url': 'http://host:11434/v1',
            'api_key': 'x',
            'models': ['qwen'],
        },
    }


def test_provider_defaults():
    s = Settings()
    assert s.providers == {}
    assert s.model_default == ''
    assert s.provider_overrides == {}
    assert s.model_pins == {}
    assert s.tier_models == {}
    # ccr/harness_default/harness_overrides are no longer fields
    assert not hasattr(s, 'ccr_managed')
    assert hasattr(s, 'harness_default')
    assert hasattr(s, 'harness_overrides')


def test_providers_roundtrip(tmp_path):
    path = str(tmp_path / 'settings.json')
    s = Settings(providers=_sample_providers(), provider_defaults={'claude': 'ollama'},
                 tier_models={'opus': 'qwen'})
    s.save(path)
    s2 = Settings.load(path)
    assert s2.providers == _sample_providers()
    assert s2.model_default == 'ollama'
    assert s2.tier_models['ollama']['opus'] == 'qwen'


def test_load_old_file_without_provider_keys(tmp_path):
    """An old settings.json predating the model fields loads with defaults."""
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'font_size': 12}))
    s = Settings.load(str(path))
    assert s.providers == {}
    assert s.model_default == ''


def test_effective_provider_global_default():
    s = Settings(providers=_sample_providers(), provider_defaults={'claude': 'ollama'})
    assert s.effective_provider('/p/a', 'claude') == 'ollama'


def test_effective_provider_per_project_override():
    s = Settings(providers=_sample_providers(), provider_defaults={'claude': 'ollama'},
                 provider_overrides={'/p/a': ''})
    assert s.effective_provider('/p/a', 'claude') == ''          # pinned to native
    assert s.effective_provider('/p/b', 'claude') == 'ollama'    # follows default


def test_effective_harness_defaults_to_claude():
    assert Settings().effective_harness('/p') == 'claude'
    assert Settings(providers=_sample_providers(),
                    provider_defaults={'claude': 'ollama'}).effective_harness('/p') == 'claude'


def test_effective_model_reads_model_pins_only():
    s = Settings(providers=_sample_providers(), provider_defaults={'claude': 'ollama'},
                 provider_overrides={'/p': 'ollama'},
                 model_pins={'/p': 'ollama/qwen'})
    assert s.effective_provider('/p', 'claude') == 'ollama'
    assert s.effective_model('/p') == 'ollama/qwen'
    # Provider pin alone does not invent a model pin.
    s2 = Settings(providers=_sample_providers(),
                  provider_overrides={'/p': 'ollama'})
    assert s2.effective_model('/p') == ''


def test_stale_provider_override_is_native():
    """An override naming a deleted/unknown provider is stale → native
    (same spirit as stale model pins; the old fall-back-to-global-default was
    the cross-harness leak)."""
    s = Settings(providers=_sample_providers(), provider_defaults={'claude': 'ollama'},
                 provider_overrides={'/p': 'not-a-provider'})
    assert s.effective_provider('/p', 'claude') == ''


def test_uses_custom_provider():
    s = Settings(providers=_sample_providers(), provider_defaults={'claude': 'ollama'})
    assert s.uses_custom_provider('/p/a') is True
    # native default
    assert Settings().uses_custom_provider('/p/a') is False
    # provider id not defined
    s2 = Settings(provider_defaults={'claude': 'ghost'})
    assert s2.uses_custom_provider('/p/a') is False
    # provider defined but no base_url
    s3 = Settings(providers={'p': {'name': 'P', 'base_url': '',
                                     'api_key': '', 'models': []}},
                  provider_defaults={'claude': 'p'})
    assert s3.uses_custom_provider('/p/a') is False


def test_any_custom_provider_active():
    assert Settings().any_custom_provider_active() is False
    s = Settings(providers=_sample_providers(), provider_defaults={'claude': 'ollama'})
    assert s.any_custom_provider_active() is True
    # custom only via a per-project override
    s2 = Settings(providers=_sample_providers(),
                  provider_overrides={'/p/a': 'ollama'})
    assert s2.any_custom_provider_active() is True


def test_save_hardens_permissions(tmp_path):
    path = str(tmp_path / 'settings.json')
    Settings(providers=_sample_providers()).save(path)
    assert (os.stat(path).st_mode & 0o777) == 0o600


# ── VTE key captures (per-harness CSI-u feeds) ───────────────────────────────

from settings import (
    DEFAULT_VTE_KEY_CAPTURES,
    match_vte_key_capture,
    normalize_vte_key_captures,
)


def test_vte_key_captures_defaults_cover_all_harnesses():
    s = Settings()
    for hid in ('claude', 'opencode', 'grok', 'kimi'):
        assert hid in s.vte_key_captures
        assert isinstance(s.vte_key_captures[hid], list)
        assert s.vte_key_captures[hid], f'{hid} should have at least Shift+Enter'


def test_vte_key_captures_shift_enter_on_all_four():
    s = Settings()
    for hid in ('claude', 'opencode', 'grok', 'kimi'):
        feed = match_vte_key_capture(
            s.vte_captures_for(hid),
            keyval=65293,  # Return
            state=1,       # SHIFT
        )
        assert feed == b'\x1b[13;2u', hid


def test_vte_key_captures_kp_enter_also_shift():
    s = Settings()
    feed = match_vte_key_capture(
        s.vte_captures_for('claude'),
        keyval=65421,  # KP_Enter
        state=1,
    )
    assert feed == b'\x1b[13;2u'


def test_vte_key_captures_grok_ctrl_semicolon_and_apostrophe():
    s = Settings()
    grok = s.vte_captures_for('grok')
    assert match_vte_key_capture(grok, keyval=59, state=4) == b'\x1b[59;5u'
    assert match_vte_key_capture(grok, keyval=39, state=4) == b'\x1b[39;5u'
    # Claude / OpenCode must NOT swallow Ctrl+; (only Grok needs the queue chord)
    assert match_vte_key_capture(s.vte_captures_for('claude'), 59, 4) is None
    assert match_vte_key_capture(s.vte_captures_for('opencode'), 59, 4) is None


def test_vte_key_captures_plain_keys_do_not_match():
    s = Settings()
    # Bare Return (no Shift) must fall through to VTE
    assert match_vte_key_capture(s.vte_captures_for('claude'), 65293, 0) is None
    # Bare semicolon (no Ctrl) must fall through
    assert match_vte_key_capture(s.vte_captures_for('grok'), 59, 0) is None


def test_vte_key_captures_roundtrip(tmp_path):
    path = str(tmp_path / 'settings.json')
    s = Settings()
    s.save(path)
    s2 = Settings.load(path)
    assert s2.vte_key_captures['grok'] == s.vte_key_captures['grok']
    assert match_vte_key_capture(s2.vte_captures_for('grok'), 59, 4) == b'\x1b[59;5u'


def test_vte_key_captures_absent_from_file_gets_defaults(tmp_path):
    """Existing settings.json without the key still gets built-in defaults."""
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'font_size': 12}))
    s = Settings.load(str(path))
    assert s.font_size == 12
    assert 'grok' in s.vte_key_captures
    assert match_vte_key_capture(s.vte_captures_for('grok'), 59, 4) == b'\x1b[59;5u'


def test_vte_key_captures_explicit_empty_disables(tmp_path):
    """An explicit empty map means no captures (user turned them off)."""
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'vte_key_captures': {}}))
    s = Settings.load(str(path))
    assert s.vte_key_captures == {}
    assert s.vte_captures_for('grok') == []
    assert match_vte_key_capture(s.vte_captures_for('grok'), 59, 4) is None


def test_vte_key_captures_partial_map_fills_missing_kimi(tmp_path):
    """Upgrade path: settings with only pre-kimi harness keys get kimi default.

    Explicit empty list for a present harness is preserved; only *missing*
    keys are filled from DEFAULT_VTE_KEY_CAPTURES.
    """
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({
        'vte_key_captures': {
            'claude': [
                {'key': 'Return', 'mods': ['shift'], 'feed': '\x1b[13;2u'},
            ],
            'opencode': [
                {'key': 'Return', 'mods': ['shift'], 'feed': '\x1b[13;2u'},
            ],
            'grok': [
                {'key': 'Return', 'mods': ['shift'], 'feed': '\x1b[13;2u'},
            ],
            # kimi intentionally absent — simulate pre-kimi settings.json
        },
    }))
    s = Settings.load(str(path))
    assert 'kimi' in s.vte_key_captures
    assert s.vte_key_captures['kimi'] == DEFAULT_VTE_KEY_CAPTURES['kimi']
    assert match_vte_key_capture(
        s.vte_captures_for('kimi'), keyval=65293, state=1,
    ) == b'\x1b[13;2u'
    # Present keys untouched (including if they were customized).
    assert len(s.vte_key_captures['grok']) == 1


def test_vte_key_captures_explicit_empty_harness_not_overwritten(tmp_path):
    """Explicit empty list for a harness means user disabled that harness."""
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({
        'vte_key_captures': {
            'claude': [],
            'opencode': [
                {'key': 'Return', 'mods': ['shift'], 'feed': '\x1b[13;2u'},
            ],
        },
    }))
    s = Settings.load(str(path))
    assert s.vte_key_captures['claude'] == []
    assert s.vte_captures_for('claude') == []
    # Missing keys still filled.
    assert 'kimi' in s.vte_key_captures
    assert s.vte_key_captures['kimi']


def test_vte_key_captures_custom_entry(tmp_path):
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({
        'vte_key_captures': {
            'grok': [
                {'key': 'period', 'mods': ['control'], 'feed': '\x1b[46;5u'},
            ],
        },
    }))
    s = Settings.load(str(path))
    assert match_vte_key_capture(s.vte_captures_for('grok'), 46, 4) == b'\x1b[46;5u'
    # Custom list replaces defaults for that harness — Shift+Enter gone unless listed
    assert match_vte_key_capture(s.vte_captures_for('grok'), 65293, 1) is None


def test_normalize_vte_key_captures_drops_garbage():
    raw = {
        'grok': [
            {'key': 'semicolon', 'mods': ['control'], 'feed': '\x1b[59;5u'},
            {'key': '', 'mods': ['control'], 'feed': 'x'},       # empty key
            {'key': 'Return', 'mods': 'shift', 'feed': 'x'},     # mods not list
            'not-a-dict',
            {'key': 'Return', 'mods': ['shift']},                # missing feed
        ],
        12: [{'key': 'Return', 'mods': ['shift'], 'feed': 'x'}],  # non-str harness
        'claude': 'not-a-list',
    }
    out = normalize_vte_key_captures(raw)
    assert list(out.keys()) == ['grok']
    assert len(out['grok']) == 1
    assert out['grok'][0]['key'] == 'semicolon'


def test_default_vte_key_captures_constant_matches_report():
    """Pin the report's CSI-u sequences so a typo can't silently ship."""
    grok = { (e['key'], tuple(e['mods'])): e['feed']
             for e in DEFAULT_VTE_KEY_CAPTURES['grok'] }
    assert grok[('Return', ('shift',))] == '\x1b[13;2u'
    assert grok[('semicolon', ('control',))] == '\x1b[59;5u'
    assert grok[('apostrophe', ('control',))] == '\x1b[39;5u'


# --- Per-harness provider defaults (2026-10-05) -----------------------------

_PROV = {
    'ollama': {'name': 'Ollama', 'base_url': 'http://x', 'models': []},
    'kimi-code': {'name': 'Kimi Code', 'base_url': 'http://y', 'models': []},
}


def test_bug_grok_project_does_not_inherit_claude_default():
    """THE round-5 bug: claude's default provider (Ollama) leaked onto every
    unpinned grok project because model_default was global. Provider defaults
    are per-harness now: grok absent from provider_defaults → native."""
    s = Settings(providers=_PROV, provider_defaults={'claude': 'ollama'},
                 harness_default='grok')
    assert s.effective_provider('/p', 'grok') == ''
    assert s.effective_provider('/p', 'claude') == 'ollama'
    from models import build_grok_spawn_env, build_spawn_env
    # Same project, both harnesses: grok native (no env), claude on Ollama.
    assert build_grok_spawn_env(s, '/p') == (None, None)
    env, _ = build_spawn_env(s, '/p')
    assert env is not None and env['ANTHROPIC_BASE_URL'] == 'http://x'


def test_provider_defaults_override_and_native():
    s = Settings(providers=_PROV,
                 provider_defaults={'claude': 'ollama', 'grok': 'kimi-code'})
    assert s.effective_provider('/p', 'claude') == 'ollama'
    assert s.effective_provider('/p', 'grok') == 'kimi-code'
    s.provider_overrides = {'/p': ''}
    assert s.effective_provider('/p', 'grok') == ''     # explicit native wins
    s.provider_overrides = {'/p': 'ollama'}
    assert s.effective_provider('/p', 'grok') == 'ollama'  # override wins


def test_migration_model_default_becomes_claude_default(tmp_path):
    """The old GLOBAL model_default was semantically Claude's (the Models-page
    combo said 'Default Provider, Claude Code') → provider_defaults['claude'];
    grok gets NO default (native). model_default is never persisted again."""
    p = str(tmp_path / 'settings.json')
    with open(p, 'w') as f:
        json.dump({'model_default': 'ollama', 'providers': _PROV}, f)
    s = Settings.load(p)
    assert s.provider_defaults.get('claude') == 'ollama'
    assert 'grok' not in s.provider_defaults
    orig_save = s.save
    s.save = lambda path=None: orig_save(p)
    s.save()
    data = json.loads(open(p).read())
    assert data.get('provider_defaults', {}).get('claude') == 'ollama'
    # Mirror: the legacy key carries claude's migrated default for old apps.
    assert data.get('model_default') == 'ollama'
    # And grok stays native under the migrated default.
    assert s.effective_provider('/p', 'grok') == ''


def test_set_provider_default_persists_and_reloads(tmp_path):
    p = str(tmp_path / 'settings.json')
    s = Settings(providers=_PROV)
    orig = s.save
    s.save = lambda path=None: orig(p)
    s.set_provider_default('grok', 'kimi-code')
    s.set_provider_default('claude', '')          # native clears the key
    s.set_provider_default('kimi', 'ollama')      # inert but stored
    s2 = Settings.load(p)
    assert s2.provider_defaults == {'grok': 'kimi-code', 'kimi': 'ollama'}
    assert s2.effective_provider('/p', 'grok') == 'kimi-code'
    # Mirror pins claude (native here) even though only grok/kimi have
    # defaults — a stale legacy value can never resurrect a cleared default.
    data = json.loads(open(p).read())
    assert data['model_default'] == ''
    assert data['provider_defaults'] == {'grok': 'kimi-code', 'kimi': 'ollama'}
