"""Gateway root → per-family API base. OpenCode Go is the first preset."""
import os

from settings import Settings
from models import (
    build_grok_spawn_env, build_spawn_env, build_tier_options,
    ensure_grok_home, resolve_grok_model, resolve_tier_model,
)
from provider_apis import (
    API_ANTHROPIC, API_OPENAI, api_base, catalog_ids, models_for_family,
)
from strict_chat_proxy import stop_strict_chat_proxies


GO = {
    'name': 'OpenCode Go',
    'base_url': 'https://opencode.ai/inference/go/',
    'api_key': 'test-key',
    'models': [],
}


def test_ollama_and_kimi_keep_todays_urls():
    ollama = {'base_url': 'http://localhost:11434', 'models': ['qwen']}
    kimi = {'base_url': 'https://api.kimi.com/coding/', 'models': ['k3']}
    assert api_base(ollama, API_ANTHROPIC) == 'http://localhost:11434'
    assert api_base(ollama, API_OPENAI) == 'http://localhost:11434/v1'
    assert api_base(kimi, API_ANTHROPIC) == 'https://api.kimi.com/coding'
    assert api_base(kimi, API_OPENAI) == 'https://api.kimi.com/coding/v1'


def test_go_preset_splits_families_and_hides_the_wrong_api():
    assert api_base(GO, API_ANTHROPIC) == 'https://opencode.ai/inference/go/anthropic'
    assert api_base(GO, API_OPENAI) == 'https://opencode.ai/inference/go/openai/v1'
    claude = models_for_family(GO, API_ANTHROPIC)
    grok = models_for_family(GO, API_OPENAI)
    assert claude[0] == 'claude-haiku-5-5'
    assert 'qwen3.7-plus' in claude and 'kimi-k3' in claude
    assert 'glm-5.3' not in claude
    assert 'grok-4.7' not in claude and 'grok-4.7' not in grok
    assert 'gemini-4-argon-contributor' not in claude
    assert 'gemini-4-argon-contributor' not in grok
    assert grok[0] == 'kimi-k3'
    assert 'glm-5.3' in grok and 'claude-haiku-5-5' not in grok


def test_explicit_selection_narrows_the_preset_catalog():
    prov = dict(GO, models=['glm-5.3', 'claude-haiku-5-5', 'grok-4.7'])
    assert models_for_family(prov, API_ANTHROPIC) == ['claude-haiku-5-5']
    assert models_for_family(prov, API_OPENAI) == ['glm-5.3']


def test_empty_compat_turns_the_go_forwarder_off(monkeypatch, tmp_path):
    monkeypatch.setattr(
        'settings.DEFAULT_SETTINGS_PATH', str(tmp_path / 'settings.json'))
    prov = dict(GO, compat={})
    s = Settings(providers={'go': prov}, provider_defaults={'grok': 'go'})
    env, reason = build_grok_spawn_env(s, '/p')
    assert reason is None
    assert env['GROK_MODELS_BASE_URL'] == 'https://opencode.ai/inference/go/openai/v1'
    assert 'PM_COMPAT_SESSION' not in env
    home = ensure_grok_home('go', prov)
    text = open(os.path.join(home, 'config.toml')).read()
    assert 'base_url = "https://opencode.ai/inference/go/openai/v1"' in text
    assert 'env_http_headers' not in text
    stop_strict_chat_proxies()


def test_another_provider_opts_into_the_same_compat(monkeypatch, tmp_path):
    monkeypatch.setattr(
        'settings.DEFAULT_SETTINGS_PATH', str(tmp_path / 'settings.json'))
    prov = {
        'name': 'Example',
        'base_url': 'https://example.test/v1',
        'api_key': 'k',
        'models': ['m'],
        'compat': {
            'grok': {
                'strip_message_fields': ['model_id'],
                'session_header': 'x-tenant',
            },
        },
    }
    s = Settings(providers={'ex': prov}, provider_defaults={'grok': 'ex'})
    env, reason = build_grok_spawn_env(s, '/p')
    assert reason is None
    assert env['GROK_MODELS_BASE_URL'].startswith('http://127.0.0.1:')
    assert env['PM_COMPAT_SESSION'].startswith('ses-')
    home = ensure_grok_home('ex', prov)
    text = open(os.path.join(home, 'config.toml')).read()
    assert 'env_http_headers = { "x-tenant" = "PM_COMPAT_SESSION" }' in text
    assert 'base_url = "http://127.0.0.1:' in text
    stop_strict_chat_proxies()


def test_saved_apis_suppress_the_preset():
    prov = {
        'base_url': 'https://opencode.ai/inference/go',
        'apis': {'anthropic': '/custom', 'openai': 'https://example.test/v1'},
        'models': ['m'],
    }
    assert api_base(prov, API_ANTHROPIC) == 'https://opencode.ai/inference/go/custom'
    assert api_base(prov, API_OPENAI) == 'https://example.test/v1'
    # No model_apis on an explicit map: every selected id is offered.
    assert models_for_family(prov, API_ANTHROPIC) == ['m']
    assert catalog_ids(prov) == ['m']


def test_claude_spawn_uses_the_anthropic_base():
    s = Settings(providers={'go': GO}, provider_defaults={'claude': 'go'})
    env, reason = build_spawn_env(s, '/p')
    assert reason is None
    assert env['ANTHROPIC_BASE_URL'] == 'https://opencode.ai/inference/go/anthropic'
    assert env['ANTHROPIC_AUTH_TOKEN'] == 'test-key'
    assert env['ANTHROPIC_DEFAULT_HAIKU_MODEL'] == 'claude-haiku-5-5'
    assert env['OLLAMA_HOST'] == 'https://opencode.ai/inference/go/'
    ids, _labels = build_tier_options(s.providers, 'go')
    assert 'claude-haiku-5-5' in ids
    assert 'glm-5.3' not in ids
    assert resolve_tier_model(s, 'go', 'haiku') == 'claude-haiku-5-5'


def test_grok_spawn_uses_the_openai_base(monkeypatch, tmp_path):
    monkeypatch.setattr(
        'settings.DEFAULT_SETTINGS_PATH', str(tmp_path / 'settings.json'))
    s = Settings(providers={'go': GO}, provider_defaults={'grok': 'go'})
    env, reason = build_grok_spawn_env(s, '/p')
    assert reason is None
    assert env['GROK_MODELS_BASE_URL'].startswith('http://127.0.0.1:')
    assert env['GROK_MODELS_BASE_URL'].endswith('/v1')
    assert env['XAI_API_KEY'] == 'test-key'
    assert env['PM_COMPAT_SESSION'].startswith('ses-')
    assert resolve_grok_model(s, '/p') == 'kimi-k3'
    home = ensure_grok_home('go', GO)
    text = open(os.path.join(home, 'config.toml')).read()
    assert 'base_url = "http://127.0.0.1:' in text
    assert '[model."kimi-k3"]' in text
    assert '[model."grok-4.7"]' not in text
    assert '[model."claude-haiku-5-5"]' not in text
    assert 'session_summary = "kimi-k3"' in text
    assert 'env_http_headers = { "x-opencode-session" = "PM_COMPAT_SESSION" }' in text
    resumed, _ = build_grok_spawn_env(s, '/p', session_id='01ab-session')
    assert resumed['PM_COMPAT_SESSION'] == 'ses-01ab-session'
    again, _ = build_grok_spawn_env(s, '/p', session_id='01ab-session')
    assert again['PM_COMPAT_SESSION'] == resumed['PM_COMPAT_SESSION']
    stop_strict_chat_proxies()
