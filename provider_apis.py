"""Resolve a provider gateway to the base URL a harness actually calls.

One provider has one ``base_url`` (the gateway root; the model list stays
``<root>/v1/models``). A harness speaks one API family. ``api_base`` joins
the root with that family's path when the provider declares ``apis``.
With no ``apis`` map, Claude keeps the root and Grok still appends ``/v1``
when the path has no version segment (Ollama, Kimi Code).

``model_apis`` tags a model id with the families that accept it. A missing
map means every selected model is offered to every family. A present map
hides a model from a family it is not tagged for, so a mixed gateway does
not send Gemini to Claude or a Responses-only model to Grok.

A built-in preset fills ``apis`` and ``model_apis`` when the saved record
does not. OpenCode Go is the first preset. A future gateway is another
preset, or those two fields on the provider record. Spawn code never
special-cases a vendor.
"""

from __future__ import annotations

API_ANTHROPIC = 'anthropic'
API_OPENAI = 'openai'
API_OPENAI_RESPONSES = 'openai-responses'
API_GEMINI = 'gemini'

# Families ProjectMan's harnesses speak today. Kimi and OpenCode stay
# native-only until they consume this resolver.
HARNESS_API = {
    'claude': API_ANTHROPIC,
    'grok': API_OPENAI,
}

_1M_SUFFIX = '[1m]'

# OpenCode Go, from the Console docs (2026-10-22). Claude Code's harness
# page names the Anthropic-capable set (Haiku, Kimi K3, DeepSeek V4,
# MiniMax M3, Qwen). The endpoint table names Chat Completions vs
# Responses vs Gemini. A model can carry both.
# Fields Grok's chat-completions body adds that a strict gateway rejects.
# A provider opts in by listing them under compat.<harness>.strip_message_fields.
STRICT_CHAT_FIELDS = ('model_id', 'reasoning_content', 'reasoning')

# Harnesses the provider editor offers compat controls for. The stored map
# is not limited to these ids; a later harness reads the same keys.
HARNESS_COMPAT_IDS = (
    ('claude', 'Claude'),
    ('grok', 'Grok'),
    ('kimi', 'Kimi'),
    ('opencode', 'OpenCode'),
)

_OPENCODE_GO = 'https://opencode.ai/inference/go'
_GO_APIS = {
    API_ANTHROPIC: '/anthropic',
    API_OPENAI: '/openai/v1',
    API_OPENAI_RESPONSES: '/openai/v1',
    API_GEMINI: '/google/v1beta',
}
# Insertion order is the default-model order within a family.
_GO_MODELS = (
    ('claude-haiku-5-5', (API_ANTHROPIC,)),
    ('qwen3.7-plus', (API_ANTHROPIC,)),
    ('qwen3.8-flash', (API_ANTHROPIC,)),
    ('qwen3.8-max', (API_ANTHROPIC,)),
    ('minimax-m3', (API_ANTHROPIC,)),
    ('kimi-k3', (API_ANTHROPIC, API_OPENAI)),
    ('deepseek-v4.1-flash', (API_ANTHROPIC, API_OPENAI)),
    ('deepseek-v4-pro', (API_ANTHROPIC, API_OPENAI)),
    ('glm-5.3-flash', (API_OPENAI,)),
    ('glm-5.3', (API_OPENAI,)),
    ('glm-5.2', (API_OPENAI,)),
    ('kimi-k2.7-code', (API_OPENAI,)),
    ('longcat-2.0', (API_OPENAI,)),
    ('longcat-2.5-preview-free', (API_OPENAI,)),
    ('mimo-v2.6-flash', (API_OPENAI,)),
    ('mimo-v2.6-pro', (API_OPENAI,)),
    ('mimo-v2.5', (API_OPENAI,)),
    ('mimo-v2.5-pro', (API_OPENAI,)),
    ('minimax-m3.1-flash', (API_OPENAI,)),
    ('hy4-preview', (API_OPENAI,)),
    ('hy3', (API_OPENAI,)),
    ('step-5-preview', (API_OPENAI,)),
    ('beam-free', (API_OPENAI,)),
    ('grok-4.7', (API_OPENAI_RESPONSES,)),
    ('gpt-6-luna', (API_OPENAI_RESPONSES,)),
    ('gpt-5.6-luna', (API_OPENAI_RESPONSES,)),
    ('muse-spark-1.3-contributor', (API_OPENAI_RESPONSES,)),
    ('muse-spark-1.2-contributor', (API_OPENAI_RESPONSES,)),
    ('gemini-4-argon-contributor', (API_GEMINI,)),
)

_PRESETS = (
    {
        'base': _OPENCODE_GO,
        'apis': _GO_APIS,
        'order': [mid for mid, _fams in _GO_MODELS],
        'model_apis': {mid: fams for mid, fams in _GO_MODELS},
        # Grok replays model_id on chat messages and Go requires a session
        # header. Claude speaks Anthropic and does not. Turn either off by
        # saving compat on the provider (an empty map disables both).
        'compat': {
            'grok': {
                'strip_message_fields': list(STRICT_CHAT_FIELDS),
                'session_header': 'x-opencode-session',
            },
        },
    },
)


def bare_model_id(mid):
    """Strip a trailing ``[1m]`` flag. Local copy so this module does not
    import ``models`` (``models`` imports this module)."""
    if isinstance(mid, str) and mid.endswith(_1M_SUFFIX):
        return mid[:-len(_1M_SUFFIX)]
    return mid


def _norm_base(url):
    if not isinstance(url, str):
        return ''
    return url.strip().rstrip('/').lower()


def preset_for_base(base_url):
    """The built-in preset for this gateway root, or None."""
    key = _norm_base(base_url)
    if not key:
        return None
    for preset in _PRESETS:
        if key == preset['base']:
            return preset
    return None


def _as_families(value):
    if isinstance(value, str) and value:
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(v for v in value if isinstance(v, str) and v)
    return ()


def effective_routing(provider):
    """``(apis, model_apis, preset)`` after applying a built-in preset.

    A saved ``apis`` map suppresses the preset entirely (the record is
    authoritative). A saved ``model_apis`` map replaces the preset's tags.
    """
    if not isinstance(provider, dict):
        return None, None, None
    own_apis = provider.get('apis')
    own_models = provider.get('model_apis')
    apis = own_apis if isinstance(own_apis, dict) else None
    model_apis = own_models if isinstance(own_models, dict) else None
    preset = None if apis is not None else preset_for_base(provider.get('base_url'))
    if preset is not None:
        apis = dict(preset['apis'])
        if model_apis is None:
            model_apis = dict(preset['model_apis'])
    return apis, model_apis, preset


def effective_compat(provider):
    """The provider's per-harness compat map.

    A saved ``compat`` object is authoritative, including ``{}`` (nothing
    on, even when the gateway has a preset). When the key is absent, a
    built-in preset may supply one. Unknown shapes degrade to ``{}``.
    """
    if not isinstance(provider, dict):
        return {}
    own = provider.get('compat') if 'compat' in provider else None
    if isinstance(own, dict):
        return own
    preset = preset_for_base(provider.get('base_url'))
    compat = preset.get('compat') if isinstance(preset, dict) else None
    return dict(compat) if isinstance(compat, dict) else {}


def harness_compat(provider, harness_id):
    """What ``harness_id`` should do for this provider.

    ``strip_message_fields`` empty and ``session_header`` empty means the
    harness talks to the gateway directly, with no extra header.
    """
    compat = effective_compat(provider)
    block = compat.get(harness_id) if isinstance(compat, dict) else None
    fields = []
    header = ''
    if isinstance(block, dict):
        raw = block.get('strip_message_fields')
        if isinstance(raw, str) and raw.strip():
            fields = [raw.strip()]
        elif isinstance(raw, (list, tuple)):
            fields = [f.strip() for f in raw if isinstance(f, str) and f.strip()]
        raw_header = block.get('session_header')
        if isinstance(raw_header, str):
            header = raw_header.strip()
    return {'strip_message_fields': fields, 'session_header': header}


def catalog_ids(provider):
    """Model ids on this provider, in catalog order.

    A non-empty ``models`` list is the user's selection. An empty list on
    a preset gateway uses the preset's known ids, so a freshly added
    OpenCode Go provider has Claude and Grok models before the checkboxes
    are touched. Any other empty list stays empty.
    """
    if not isinstance(provider, dict):
        return []
    raw = provider.get('models')
    selected = [m for m in raw if isinstance(m, str) and m] \
        if isinstance(raw, list) else []
    if selected:
        return selected
    _apis, model_apis, preset = effective_routing(provider)
    if preset is not None and model_apis is not None \
            and not isinstance(provider.get('model_apis'), dict):
        return list(preset['order'])
    return []


def model_families(provider, model_id):
    """Families that accept ``model_id``, or None when the provider does
    not tag models (every selected id is offered to every family)."""
    _apis, model_apis, _preset = effective_routing(provider)
    if not isinstance(model_apis, dict) or not model_apis:
        return None
    fams = _as_families(model_apis.get(bare_model_id(model_id)))
    return set(fams)


def models_for_family(provider, family):
    """Selected (or preset) model ids that this family can call."""
    ids = catalog_ids(provider)
    out = []
    for mid in ids:
        fams = model_families(provider, mid)
        if fams is None or family in fams:
            out.append(mid)
    return out


def join_api_base(base_url, spec):
    """Join a gateway root with a relative API path, or return an absolute
    ``spec`` unchanged."""
    if not isinstance(spec, str) or not spec.strip():
        return (base_url or '').strip().rstrip('/')
    spec = spec.strip()
    if spec.startswith('http://') or spec.startswith('https://'):
        return spec.rstrip('/')
    base = (base_url or '').strip().rstrip('/')
    if not spec.startswith('/'):
        spec = '/' + spec
    return base + spec


def api_base(provider, family):
    """Base URL for ``family`` on this provider.

    Declared ``apis[family]`` wins (preset or the record). Otherwise
    ``openai`` uses the historical Grok ``/v1`` derivation and every other
    family uses the gateway root, which is what Claude does today.
    """
    if not isinstance(provider, dict):
        return ''
    base = provider.get('base_url') or ''
    apis, _model_apis, _preset = effective_routing(provider)
    if isinstance(apis, dict):
        spec = apis.get(family)
        if isinstance(spec, str) and spec.strip():
            return join_api_base(base, spec)
    if family == API_OPENAI:
        # Lazy: models imports this module, and owns the /v1 derivation.
        from models import _grok_base_url
        return _grok_base_url(base)
    return (base or '').strip().rstrip('/')
