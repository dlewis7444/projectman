import copy
import os
import re
import json
import tempfile
import urllib.parse
from dataclasses import dataclass, asdict, field


DEFAULT_SETTINGS_PATH = os.path.expanduser('~/.ProjectMan/settings.json')

# ntfy publish target. Empty server at publish time means this origin.
# Topic names are the ntfy rule: letters, digits, '-' and '_', 1–64 chars.
DEFAULT_NTFY_SERVER = 'https://ntfy.sh'
_NTFY_TOPIC_RE = re.compile(r'^[-_A-Za-z0-9]{1,64}$')


def ntfy_publish_url(server: str, topic: str) -> str | None:
    """Return ``{server}/{topic}``, or None when either part is unusable.

    ``server`` is an http(s) origin with no path, user, query, or fragment.
    A blank server falls back to ``https://ntfy.sh``.
    """
    topic = (topic or '').strip()
    if not _NTFY_TOPIC_RE.fullmatch(topic):
        return None
    base = (server or '').strip().rstrip('/')
    if not base:
        base = DEFAULT_NTFY_SERVER
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    if parsed.path not in ('', '/'):
        return None
    return f'{parsed.scheme}://{parsed.netloc}/{topic}'


# One-shot migration only: legacy spawn auto-appended ``[1m]`` for model ids
# matching this pattern when used on Opus/Fable. After migration the UI toggle
# owns the flag; this regex must not be used at spawn time.
_LEGACY_1M_MODEL_RE = re.compile(r'glm|deepseek', re.IGNORECASE)

# The Claude Code model tiers. PM can pin each independently to any model
# defined on the active provider (free-text ids), or leave a tier on '' to use
# the provider's first/default model. See models.build_spawn_env.
TIERS = ('opus', 'sonnet', 'haiku', 'subagent', 'fable')

# VTE does not pass many modified chords through correctly:
#   * GTK4/Wayland strips Shift on Enter before VTE sees it
#   * VTE encodes Ctrl+punctuation (e.g. Ctrl+; / Ctrl+') as bare punctuation
# ProjectMan intercepts these at CAPTURE and feeds Kitty CSI-u sequences so the
# harness receives the intended binding. Per-harness lists live in settings.json
# under ``vte_key_captures`` — not hard-coded in terminal.py.
#
# Entry shape: {"key": <Gdk key name>, "mods": ["shift"|"control"|…], "feed": "<csi-u>"}
# ``Return`` also matches KP_Enter. Feed is the exact byte sequence for feed_child.
DEFAULT_VTE_KEY_CAPTURES = {
    'claude': [
        {'key': 'Return', 'mods': ['shift'], 'feed': '\x1b[13;2u'},
    ],
    'opencode': [
        {'key': 'Return', 'mods': ['shift'], 'feed': '\x1b[13;2u'},
    ],
    'grok': [
        {'key': 'Return', 'mods': ['shift'], 'feed': '\x1b[13;2u'},
        # Grok prompt-queue toggle (Linux primary + Windows-console alt).
        # See docs/grok-ctrl-semicolon-queue-shortcut.md.
        {'key': 'semicolon', 'mods': ['control'], 'feed': '\x1b[59;5u'},
        {'key': 'apostrophe', 'mods': ['control'], 'feed': '\x1b[39;5u'},
    ],
    'kimi': [
        {'key': 'Return', 'mods': ['shift'], 'feed': '\x1b[13;2u'},
    ],
}

# Gdk key name → keyvals (stable numeric values; Return pairs with KP_Enter).
_VTE_KEY_NAME_TO_KEYVALS = {
    'return': (65293, 65421),       # Gdk.KEY_Return, Gdk.KEY_KP_Enter
    'enter': (65293, 65421),
    'semicolon': (59,),             # Gdk.KEY_semicolon
    'apostrophe': (39,),            # Gdk.KEY_apostrophe
    'period': (46,),                # Gdk.KEY_period
}

# Modifier name → Gdk.ModifierType mask bits (int) — headless-testable.
_VTE_MOD_NAME_TO_MASK = {
    'shift': 1,                     # SHIFT_MASK
    'control': 4,                   # CONTROL_MASK
    'ctrl': 4,
    'alt': 8,                       # ALT_MASK / MOD1
    'mod1': 8,
    'super': 67108864,              # SUPER_MASK
}


def default_vte_key_captures() -> dict:
    """Deep copy of DEFAULT_VTE_KEY_CAPTURES (safe default_factory)."""
    return copy.deepcopy(DEFAULT_VTE_KEY_CAPTURES)


def normalize_vte_key_captures(raw) -> dict:
    """Return a sanitized ``{harness_id: [entry, ...]}`` map.

    Drops non-dict harness buckets and malformed entries. Does not invent
    missing harness keys — an explicit empty map means "no captures".
    """
    if not isinstance(raw, dict):
        return {}
    out = {}
    for harness_id, entries in raw.items():
        if not isinstance(harness_id, str) or not harness_id:
            continue
        if not isinstance(entries, list):
            continue
        clean = []
        for ent in entries:
            if not isinstance(ent, dict):
                continue
            key = ent.get('key')
            feed = ent.get('feed')
            mods = ent.get('mods', [])
            if not isinstance(key, str) or not key.strip():
                continue
            if not isinstance(feed, str) or not feed:
                continue
            if not isinstance(mods, list):
                continue
            mod_names = []
            for m in mods:
                if isinstance(m, str) and m.strip():
                    mod_names.append(m.strip().lower())
            clean.append({
                'key': key.strip(),
                'mods': mod_names,
                'feed': feed,
            })
        out[harness_id] = clean
    return out


def fill_missing_vte_key_captures(captures: dict) -> dict:
    """Fill harness keys present in defaults but absent from a partial map.

    Upgrade path for existing ``settings.json`` written before a new harness
    was added (e.g. kimi): missing keys get ``DEFAULT_VTE_KEY_CAPTURES`` entries.

    * Fully empty map ``{}`` is intentional (user disabled all) — left alone.
    * Explicit empty list for a harness is intentional — that key is present,
      so it is **not** overwritten.
    * Only **missing** keys are filled; present keys (empty or not) stay.
    """
    if not isinstance(captures, dict) or not captures:
        return captures if isinstance(captures, dict) else {}
    out = dict(captures)
    for hid, entries in DEFAULT_VTE_KEY_CAPTURES.items():
        if hid not in out:
            out[hid] = copy.deepcopy(entries)
    return out


def match_vte_key_capture(captures, keyval: int, state: int) -> bytes | None:
    """If ``(keyval, state)`` matches a capture entry, return feed bytes.

    Required mods must all be present; extra mods (CapsLock, etc.) are allowed.
    Unknown key names never match. Pure / headless (no Gdk import).
    """
    if not captures:
        return None
    state_bits = int(state)
    for ent in captures:
        if not isinstance(ent, dict):
            continue
        key_name = (ent.get('key') or '').strip().lower()
        keyvals = _VTE_KEY_NAME_TO_KEYVALS.get(key_name)
        if not keyvals:
            # Allow a bare decimal keyval string as escape hatch.
            try:
                keyvals = (int(key_name),)
            except (TypeError, ValueError):
                continue
        if keyval not in keyvals:
            continue
        mods = ent.get('mods') or []
        needed = 0
        ok = True
        for m in mods:
            if not isinstance(m, str):
                ok = False
                break
            mask = _VTE_MOD_NAME_TO_MASK.get(m.strip().lower())
            if mask is None:
                ok = False
                break
            needed |= mask
        if not ok:
            continue
        if (state_bits & needed) != needed:
            continue
        feed = ent.get('feed')
        if not isinstance(feed, str) or not feed:
            continue
        return feed.encode('latin-1', errors='replace')
    return None


@dataclass
class Settings:
    projects_dir: str = '~/.ProjectMan/projects'
    claude_binary: str = ''
    resume_projects: bool = True
    font_size: int = 11
    scrollback_lines: int = 10000
    audible_bell: bool = False
    multiplexer: str = 'none'
    theme: str = 'argonaut'
    debug_logging: bool = False
    sidebar_width: int = 220
    paa_enabled: bool = False
    paa_loop_interval_minutes: int = 30
    paa_budget_tokens: int = 100000
    paa_budget_used: int = 0
    paa_budget_unlimited: bool = False
    paa_allow_haiku: bool = True
    paa_autonomy_level: str = 'suggest'
    paa_budget_month: str = ''
    paa_chat_model: str = 'sonnet'
    paa_scan_model: str = 'haiku'
    paa_stale_days: int = 60
    ntfy_enabled: bool = False
    # Origin only (https://ntfy.sh or a self-hosted server). Topic is separate.
    ntfy_server: str = DEFAULT_NTFY_SERVER
    ntfy_topic: str = ''
    # --- Model layer (Claude-Only + first-class model axis, 2026-06) ---
    # providers: {provider_id: {"name": str, "base_url": str, "api_key": str,
    #                           "models": [str, ...],
    #                           "max_context_tokens": int,  # optional
    #                           "compat": {harness_id: {
    #                               "strip_message_fields": [str, ...],
    #                               "session_header": str,
    #                           }},  # optional; absent → a preset may fill it.
    #                                    # {} turns the preset's compat off.
    #                          }}
    #   ``models`` is a LIST of free-text model-id strings. A trailing ``[1m]``
    #   is the per-model 1M-context flag (CC strips it before the API call);
    #   the provider editor's 1M toggle encodes/strips that suffix. Optional
    #   ``max_context_tokens`` injects CLAUDE_CODE_MAX_CONTEXT_TOKENS on spawn
    #   for that custom provider only (native Anthropic is untouched).
    providers: dict = field(default_factory=dict)
    # provider_defaults: {harness_id: provider_id} — per-harness DEFAULT
    # provider ('' / absent = that harness's native backend). Provider choice
    # is per-harness: claude's default must not leak onto grok (the
    # "all grok sessions defaulted to claude's Ollama" bug, 2026-10-05).
    # Edited on the Settings → Harness page ("Active Provider"); the Models
    # page no longer carries a global default.
    provider_defaults: dict = field(default_factory=dict)
    # --- Dual axes (1.4.1): provider vs model, harness-agnostic storage ---
    # provider_overrides: {project_path: provider_id | ''}
    #   Absent → follow provider_defaults[effective harness]. '' → explicit
    #   native. Custom id → Settings.providers[id]. Shared across harnesses:
    #   an override is pinned to the PROJECT, whichever harness it runs.
    provider_overrides: dict = field(default_factory=dict)
    # model_pins: {project_path: model_id}
    #   Absent → harness/provider default model. Present → adapters may pass
    #   -m (Grok/OpenCode today). Shared shape for future multi-harness picks.
    model_pins: dict = field(default_factory=dict)
    # harness_axis_memory: {project_ref: {harness_id: {provider?: str, model?: str}}}
    #   Per-harness snapshot of flat provider_overrides / model_pins for a
    #   project. Lazy: written only on harness *leave* (not on every provider
    #   pick). Flat maps remain the runtime SoT; this side map restores pins
    #   when the user switches A→B→A. Encoding: omit "provider" = follow
    #   model_default; "provider": "" = explicit native; omit "model" = no pin.
    harness_axis_memory: dict = field(default_factory=dict)
    # tier_models: {provider_id: {tier: model_id | ''}}  — per-provider tier
    # assignments. Each custom provider carries its own Opus/Sonnet/Haiku/
    # Subagent/Fable mapping against ITS model list; '' = use the provider's
    # first model. Native ('') is never a key (native spawns inject no tier env).
    # See models.resolve_tier_model / build_spawn_env.
    tier_models: dict = field(default_factory=dict)
    # --- Classifier temperature (per-provider) ---
    # Only ``CLAUDE_CODE_AUTO_MODE_TEMPERATURE`` is live in Claude Code
    # v2.1.190+ (consumed via ``F2a()`` in both classifier stages). The other
    # classifier env vars are registered-but-inert dead entries, so PM exposes
    # only this slider. Temperature is per-provider because the active provider's
    # endpoint must be able to serve the classifier model.
    # classifier_temperature: {provider_id: float} — only emitted when the pid
    #   key exists (so 0.0 can be emitted explicitly; missing key = leave unset).
    classifier_temperature: dict = field(default_factory=dict)
    # --- Harness binary ---
    # Multi-harness: harnesses map + default/overrides. claude_binary migrates
    # into harnesses['claude']['binary'] on load. Legacy settings.json keys
    # agents / agent_default / agent_overrides are dual-read in load().
    # Per harness, optional ``remote_spawn`` is the local command placed in
    # front of ssh for an interactive remote session (string, shlex-split).
    # Absent → the adapter's remote_spawn_prefix. Present and empty → ssh alone.
    harnesses: dict = field(default_factory=dict)
    harness_default: str = 'claude'
    harness_overrides: dict = field(default_factory=dict)
    # --- Host axis (remote SSH projects) ---
    # hosts: {host_id: HostProfile-as-dict} — remotes only; localhost is built-in.
    hosts: dict = field(default_factory=dict)
    # host_section_expanded: {host_id: bool} — legacy expand state (migrated to mode).
    host_section_expanded: dict = field(default_factory=dict)
    # host_section_mode: {host_id: 'all'|'active'|'hidden'}
    #   all    — section expanded, all projects visible
    #   active — section expanded, only attached/detached projects
    #   hidden — section collapsed (header only)
    # Clicking the host title cycles hidden → active → all → hidden.
    host_section_mode: dict = field(default_factory=dict)
    # remote_health_interval_sec: poll interval for remote health; 0 = off.
    remote_health_interval_sec: int = 30
    # --- VTE key captures (per harness) ---
    # {harness_id: [{"key": str, "mods": [str, ...], "feed": str}, ...]}
    # CAPTURE-phase remaps for chords VTE cannot encode (Shift+Enter, Grok
    # Ctrl+; / Ctrl+', …). Defaults cover all built-in harnesses.
    vte_key_captures: dict = field(default_factory=default_vte_key_captures)

    @property
    def resolved_projects_dir(self) -> str:
        return os.path.expanduser(self.projects_dir)

    def vte_captures_for(self, harness_id: str) -> list:
        """Normalized capture list for ``harness_id`` (possibly empty)."""
        if not isinstance(self.vte_key_captures, dict):
            return []
        entries = self.vte_key_captures.get(harness_id or '')
        if not isinstance(entries, list):
            return []
        # Re-normalize a single bucket so callers never see garbage shapes.
        cleaned = normalize_vte_key_captures({harness_id: entries})
        return cleaned.get(harness_id, [])

    @property
    def resolved_claude_binary(self) -> str:
        """The claude binary path: harnesses['claude']['binary'] wins when set,
        otherwise the legacy ``claude_binary`` key, otherwise 'claude'."""
        claude_cfg = self.harnesses.get('claude') if isinstance(self.harnesses, dict) else None
        if isinstance(claude_cfg, dict):
            from_harnesses = (claude_cfg.get('binary') or '').strip()
            if from_harnesses:
                return from_harnesses
        return self.claude_binary.strip() or 'claude'

    def effective_harness(self, project_path: str = '', host_id: str = 'localhost') -> str:
        """Return the harness id for a project.

        Per-project override wins over the global default. Empty override means
        use the default. Keys may be bare paths (legacy) or project_ref form.
        """
        from hosts import lookup_override, LOCALHOST_ID
        hid = host_id or LOCALHOST_ID
        val, found = lookup_override(self.harness_overrides, hid, project_path)
        if found:
            return val or self.harness_default
        return self.harness_default

    @property
    def model_default(self) -> str:
        """Deprecated alias for ``provider_defaults.get('claude', '')``.

        The old GLOBAL default provider (every harness inherited it — the
        bug where unpinned grok projects ran on claude's Ollama). Migrated
        one-shot in load() to provider_defaults['claude']; kept as a property
        so legacy readers/writers keep compiling while meaning claude only.
        Never persisted (asdict skips properties).
        """
        pd = self.provider_defaults if isinstance(self.provider_defaults, dict) else {}
        v = pd.get('claude', '')
        return v if isinstance(v, str) else ''

    @model_default.setter
    def model_default(self, value) -> None:
        pd = dict(self.provider_defaults) if isinstance(self.provider_defaults, dict) else {}
        if isinstance(value, str) and value:
            pd['claude'] = value
        else:
            pd.pop('claude', None)
        self.provider_defaults = pd

    def set_provider_default(self, harness_id: str, provider_id: str) -> None:
        """Set the default provider for a harness ('' = native) and save.

        The Harness page "Active Provider" combo writes through here.
        Atomic via Settings.save (tempfile + os.replace)."""
        pd = dict(self.provider_defaults) if isinstance(self.provider_defaults, dict) else {}
        if provider_id:
            pd[harness_id] = provider_id
        else:
            pd.pop(harness_id, None)
        self.provider_defaults = pd
        self.save()

    def effective_provider(self, project_path: str, harness_id: str,
                           host_id: str = 'localhost') -> str:
        """Return the active provider_id for a project ('' = native).

        The harness id is EXPLICIT (no default — a silent default is how the
        cross-harness leak happened): the per-harness default provider comes
        from ``provider_defaults[harness_id]``, never a global.

        Per-project ``provider_overrides`` wins when the key is present
        ('' = explicit native). A non-empty pin — override or default — that
        is not a known provider id is stale: native.
        """
        from hosts import lookup_override, LOCALHOST_ID
        hid = host_id or LOCALHOST_ID
        providers = self.providers if isinstance(self.providers, dict) else {}
        val, found = lookup_override(
            self.provider_overrides if isinstance(self.provider_overrides, dict)
            else None,
            hid, project_path,
        )
        if found:
            if isinstance(val, str) and val and val in providers:
                return val
            return ''
        pd = self.provider_defaults if isinstance(self.provider_defaults, dict) else {}
        dflt = pd.get(harness_id)
        if isinstance(dflt, str) and dflt and dflt in providers:
            return dflt
        return ''

    def effective_model(self, project_path: str = '', host_id: str = 'localhost') -> str:
        """Per-project model pin (Grok/OpenCode ``-m`` today; harness-agnostic).

        Reads ``model_pins`` only — never the provider axis.
        """
        from hosts import lookup_override, LOCALHOST_ID
        hid = host_id or LOCALHOST_ID
        val, found = lookup_override(
            self.model_pins if isinstance(self.model_pins, dict) else None,
            hid, project_path,
        )
        if found and isinstance(val, str) and val:
            return val
        return ''

    def model_axis_signature(self, project_path: str = '') -> str:
        """Opaque spawn-time signature for restart-staleness checks.

        Claude today is provider-shaped; Grok/OpenCode are model-pin-shaped.
        Grok (2026-10-05, custom providers) is BOTH: the signature combines
        provider + model so a change to either prompts a restart-staleness
        toast, exactly like claude's provider axis does. Storage remains
        dual-axis so future multi-harness custom providers can use both
        without another settings rewrite.
        """
        harness = self.effective_harness(project_path)
        if harness in _PROVIDER_AXIS_HARNESSES:
            provider = self.effective_provider(project_path, harness)
            if harness == 'grok':
                return f'{provider}\x00{self.effective_model(project_path)}'
            return provider
        return self.effective_model(project_path)

    def uses_custom_provider(self, project_path: str = '') -> bool:
        """True if the effective provider for this project (under its
        EFFECTIVE harness) has a base_url (spawn needs env injection rather
        than the native backend)."""
        harness = self.effective_harness(project_path)
        pid = self.effective_provider(project_path, harness)
        if not pid:
            return False
        prov = self.providers.get(pid) if isinstance(self.providers, dict) else None
        return isinstance(prov, dict) and bool(prov.get('base_url'))

    def any_custom_provider_active(self) -> bool:
        """True if any per-harness default or per-project override names a
        provider that has a base_url (env injection on its spawns)."""
        candidates = []
        if isinstance(self.provider_defaults, dict):
            candidates.extend(self.provider_defaults.values())
        if isinstance(self.provider_overrides, dict):
            candidates.extend(self.provider_overrides.values())
        for pid in candidates:
            if pid and isinstance(self.providers, dict):
                prov = self.providers.get(pid)
                if isinstance(prov, dict) and prov.get('base_url'):
                    return True
        return False

    @classmethod
    def load(cls, path: str | None = None) -> 'Settings':
        if path is None:
            path = DEFAULT_SETTINGS_PATH
        try:
            with open(path, 'r') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return cls()
            # Dual-read legacy multi-harness key names (agent → harness).
            if 'harnesses' not in data and 'agents' in data:
                data['harnesses'] = data['agents']
            if 'harness_default' not in data and 'agent_default' in data:
                data['harness_default'] = data['agent_default']
            if 'harness_overrides' not in data and 'agent_overrides' in data:
                data['harness_overrides'] = data['agent_overrides']
            # Legacy dual-use model_overrides (pre-1.4.1) — migrate after construct.
            legacy_mo = data.get('model_overrides')
            # Per-harness provider defaults (2026-10-05): the old GLOBAL
            # model_default was semantically Claude's (the Models-page combo
            # was labeled "Default Provider, Claude Code") — migrate it
            # one-shot into provider_defaults['claude']. model_default is no
            # longer a persisted field (asdict skips the compat property).
            raw_md = data.get('model_default')
            if isinstance(raw_md, str) and raw_md:
                pd = data.get('provider_defaults')
                if not isinstance(pd, dict):
                    pd = {}
                if 'claude' not in pd:
                    pd['claude'] = raw_md
                data['provider_defaults'] = pd
            known = {k: v for k, v in data.items()
                     if k in cls.__dataclass_fields__}
            inst = cls(**known)
            if isinstance(legacy_mo, dict):
                inst._legacy_model_overrides = legacy_mo
            inst._migrate_claude_binary()
            inst._migrate_old_model_shape()
            inst._migrate_provider_defaults()
            inst._migrate_host_axis()
            # Sanitize VTE capture map (drop garbage entries; keep explicit empty).
            # Then fill harness keys missing from a partial map so upgrades pick
            # up new defaults (e.g. kimi) without clobbering user empties.
            inst.vte_key_captures = fill_missing_vte_key_captures(
                normalize_vte_key_captures(inst.vte_key_captures))
            return inst
        except FileNotFoundError:
            # FB-7 (power #2): on a genuine first run (no settings.json yet),
            # PERSIST the defaults so the file exists from launch one — a user
            # who never opens Settings still gets a stable, inspectable config
            # (and tooling/back-ups have something to read). A corrupt/invalid
            # file (below) is NEVER overwritten — that path keeps the in-memory
            # defaults but leaves the on-disk file untouched for recovery.
            inst = cls()
            try:
                inst.save(path)
            except OSError:
                pass
            return inst
        except (json.JSONDecodeError, TypeError):
            return cls()

    def _migrate_provider_defaults(self) -> None:
        """Normalize the per-harness provider-defaults map (2026-10-05):
        dict with string values only, unknown harness ids dropped only when
        they collide with nothing (kept — a default for a not-yet-registered
        harness is inert). Stale provider ids are left for
        effective_provider to treat as native at read time."""
        if not isinstance(self.provider_defaults, dict):
            self.provider_defaults = {}
            return
        self.provider_defaults = {
            str(h): (v if isinstance(v, str) else '')
            for h, v in self.provider_defaults.items()
            if isinstance(h, str) and h
        }

    def _migrate_claude_binary(self) -> None:
        """Mirror a legacy ``claude_binary`` into ``harnesses['claude']['binary']``.

        Idempotent and conservative: only fills the harnesses entry when the
        legacy key holds a non-empty value AND the harnesses entry isn't already
        set, so we never forge a misleading binary path or clobber a newer
        harnesses-side value. The old key is left intact (still honored when the
        harnesses map is absent — back-compat for any code/file that reads it).
        """
        if not isinstance(self.harnesses, dict):
            self.harnesses = {}
        legacy = (self.claude_binary or '').strip()
        if not legacy:
            return
        claude_cfg = self.harnesses.get('claude')
        if not isinstance(claude_cfg, dict):
            claude_cfg = {}
            self.harnesses['claude'] = claude_cfg
        if not (claude_cfg.get('binary') or '').strip():
            claude_cfg['binary'] = legacy

    def _migrate_old_model_shape(self) -> None:
        """Migrate the pre-pivot model layer to the new provider-axis shape.

        Pre-pivot (removed in the Claude-Only pivot):
          * providers[*]['models'] was a dict ``{model_id: {"name": str}}`` with
            a sibling ``transformer``; now ``models`` is a list of free-text
            strings and ``transformer`` is gone.
          * model_default held ``'provider/model'`` strings; now bare provider
            ids ('' = native). Legacy ``model_overrides`` dual-use map is split
            into ``provider_overrides`` + ``model_pins`` (1.4.1).
          * tier_models did not exist; a pre-pivot ``'provider/model'`` default
            is split into ``model_default=provider`` + a global tier pin.
          * ccr_* fields existed; dropped by known-field filter. harness_default /
            harness_overrides are retained for multi-harness, so the ``known``-field filter already
            dropped them — nothing to do here for those.

        Defensive throughout: a malformed old shape degrades to the new default
        for that field rather than raising. Idempotent: a file already in the
        new shape passes through unchanged.
        """
        if not isinstance(self.providers, dict):
            self.providers = {}
        for pid, prov in list(self.providers.items()):
            if not isinstance(prov, dict):
                continue
            models = prov.get('models')
            if isinstance(models, dict):
                # Old shape: {model_id: {"name": str}} → [model_id, ...].
                prov['models'] = list(models.keys())
            elif isinstance(models, list):
                prov['models'] = [str(m) for m in models]
            elif models is None:
                prov['models'] = []
            else:
                prov['models'] = []
            prov.pop('transformer', None)
            # Normalize optional max_context_tokens (positive int or drop).
            mct = prov.get('max_context_tokens', None)
            if mct is None or mct == '':
                prov.pop('max_context_tokens', None)
            elif isinstance(mct, bool):
                prov.pop('max_context_tokens', None)
            elif isinstance(mct, int) and mct > 0:
                prov['max_context_tokens'] = mct
            elif isinstance(mct, float) and mct > 0 and mct == int(mct):
                prov['max_context_tokens'] = int(mct)
            elif isinstance(mct, str) and mct.strip().isdigit():
                n = int(mct.strip())
                if n > 0:
                    prov['max_context_tokens'] = n
                else:
                    prov.pop('max_context_tokens', None)
            else:
                prov.pop('max_context_tokens', None)

        # model_default: 'provider/model' → provider; ''/bare-id stay.
        if isinstance(self.model_default, str) and '/' in self.model_default:
            pid, mid = self.model_default.split('/', 1)
            self.model_default = pid
            if not isinstance(self.tier_models, dict):
                self.tier_models = {}
            sub = self.tier_models.setdefault(pid, {})
            if not isinstance(sub, dict):
                sub = {}
                self.tier_models[pid] = sub
            for tier in TIERS:
                sub.setdefault(tier, mid)
        elif not isinstance(self.model_default, str):
            self.model_default = ''

        # Split legacy dual-use model_overrides → provider_overrides + model_pins.
        self._migrate_provider_model_axes()

        # tier_models: migrate the legacy GLOBAL shape {tier: model_id} → the
        # per-provider shape {provider_id: {tier: model_id}}. The legacy dict is
        # detected by having string values. Fold it into one provider: the
        # default if it's custom, else the first custom provider, else drop
        # (the values were inert under native anyway).
        if isinstance(self.tier_models, dict) and self.tier_models and any(
                isinstance(v, str) for v in self.tier_models.values()):
            legacy = {t: v for t, v in self.tier_models.items()
                      if isinstance(v, str)}
            target = ''
            if (self.model_default and isinstance(self.providers, dict)
                    and self.model_default in self.providers):
                target = self.model_default
            elif isinstance(self.providers, dict) and self.providers:
                target = sorted(self.providers)[0]
            self.tier_models = ({target: {tier: legacy.get(tier, '')
                                          for tier in TIERS}}
                                if target else {})
        # Normalize + scrub per-provider (see _normalize_tier_models).
        self._normalize_tier_models()
        # One-shot: preserve the old spawn-time auto-[1m] for bare ids that
        # matched glm|deepseek (Opus/Fable only at the time). Runs after tier
        # scrub so pins still match the pre-suffix model list, then both the
        # models list and matching tier pins are rewritten together. After
        # this, the UI 1M toggle owns the flag; spawn emits stored ids verbatim.
        self._migrate_legacy_1m_model_ids()
        self._normalize_classifier_temperature()

    def _migrate_provider_model_axes(self) -> None:
        """Normalize provider_overrides + model_pins; split legacy model_overrides.

        Legacy ``model_overrides`` mixed Claude provider ids and Grok/OC ``-m``
        strings. Split rule (after providers are list-normalized):

          * ``''`` or value in ``providers`` → ``provider_overrides``
          * else → ``model_pins`` (model-shaped ids, including ``provider/model``)

        Also accepts a temporary ``_legacy_model_overrides`` attr set by
        :meth:`load` (not a dataclass field). Idempotent.
        """
        if not isinstance(self.provider_overrides, dict):
            self.provider_overrides = {}
        if not isinstance(self.model_pins, dict):
            self.model_pins = {}

        def _str_map(raw):
            out = {}
            if not isinstance(raw, dict):
                return out
            for path, val in raw.items():
                if isinstance(val, str):
                    out[path] = val
            return out

        self.provider_overrides = _str_map(self.provider_overrides)
        self.model_pins = _str_map(self.model_pins)

        legacy = getattr(self, '_legacy_model_overrides', None)
        if isinstance(legacy, dict) and legacy:
            providers = self.providers if isinstance(self.providers, dict) else {}
            # Prefer explicit new-map keys; only fill paths still unset.
            for path, val in legacy.items():
                if not isinstance(val, str):
                    continue
                if path in self.provider_overrides or path in self.model_pins:
                    continue
                if val == '' or val in providers:
                    self.provider_overrides[path] = val
                else:
                    # Model-shaped (incl. opencode ``provider/model`` -m ids).
                    # Ancient Claude ``provider/model`` slash forms land here
                    # too if never re-saved as bare provider ids — re-pick once.
                    self.model_pins[path] = val
        if hasattr(self, '_legacy_model_overrides'):
            del self._legacy_model_overrides

        # Drop empty model pins; keep '' only on provider_overrides (native pin).
        self.model_pins = {p: v for p, v in self.model_pins.items() if v}

    def _normalize_tier_models(self) -> None:
        """Normalize ``tier_models`` to ``{provider_id: {tier: model_id|''}}``.

        Drops entries for unknown provider ids; for each kept provider, ensures
        a dict with exactly the TIERS keys (str or ''), drops stray tier keys,
        and scrubs any tier value not on that provider's model list to ''.
        Idempotent and defensive against malformed shapes. Does NOT create
        entries for providers that have none — missing == all-default (the
        spawn path reads ``tier_models.get(pid, {})``).
        """
        if not isinstance(self.tier_models, dict) or not isinstance(self.providers, dict):
            self.tier_models = {}
            return
        for pid in list(self.tier_models.keys()):
            if pid not in self.providers:
                self.tier_models.pop(pid, None)
                continue
            sub = self.tier_models.get(pid)
            if not isinstance(sub, dict):
                sub = {}
            prov = self.providers.get(pid)
            # Preset gateways (OpenCode Go) count as having their known
            # models even before the checkbox list is saved, so a tier pin
            # to one of those ids survives reload.
            from provider_apis import catalog_ids
            models = catalog_ids(prov) if isinstance(prov, dict) else []
            new_sub = {}
            for tier in TIERS:
                v = sub.get(tier, '')
                if not isinstance(v, str):
                    v = ''
                elif v and v not in models:
                    v = ''
                new_sub[tier] = v
            self.tier_models[pid] = new_sub

    def _migrate_legacy_1m_model_ids(self) -> None:
        """Append ``[1m]`` to bare model ids that the old spawn hardcode would
        have rewritten for Opus/Fable (ids matching glm|deepseek).

        Idempotent: already-suffixed ids and non-matching ids are left alone.
        Rewrites tier_models pins that still name the bare id so they keep
        resolving after the models list is updated.
        """
        if not isinstance(self.providers, dict):
            return
        for pid, prov in self.providers.items():
            if not isinstance(prov, dict):
                continue
            models = prov.get('models')
            if not isinstance(models, list):
                continue
            rewritten = {}
            new_models = []
            for mid in models:
                if not isinstance(mid, str):
                    continue
                if (not mid.endswith('[1m]')
                        and _LEGACY_1M_MODEL_RE.search(mid)):
                    new_mid = f'{mid}[1m]'
                    rewritten[mid] = new_mid
                    new_models.append(new_mid)
                else:
                    new_models.append(mid)
            if not rewritten:
                continue
            # Deduplicate while preserving order (bare + already-suffixed → one).
            seen = set()
            deduped = []
            for m in new_models:
                if m not in seen:
                    seen.add(m)
                    deduped.append(m)
            prov['models'] = deduped
            if not isinstance(self.tier_models, dict):
                continue
            sub = self.tier_models.get(pid)
            if not isinstance(sub, dict):
                continue
            for tier in TIERS:
                v = sub.get(tier, '')
                if isinstance(v, str) and v in rewritten:
                    sub[tier] = rewritten[v]

    def _normalize_classifier_temperature(self) -> None:
        """Normalize the per-provider classifier-temperature dict.

        Keeps only known providers with finite numeric temperatures. Missing
        provider keys mean "leave unset" for the spawn path.
        """
        if not isinstance(self.classifier_temperature, dict):
            self.classifier_temperature = {}
            return
        if not isinstance(self.providers, dict):
            self.classifier_temperature = {}
            return
        for pid in list(self.classifier_temperature.keys()):
            if pid not in self.providers:
                self.classifier_temperature.pop(pid, None)
                continue
            v = self.classifier_temperature[pid]
            if not isinstance(v, (int, float)) or not __import__('math').isfinite(v):
                self.classifier_temperature.pop(pid, None)

    def _migrate_host_axis(self) -> None:
        """Normalize host-axis fields and project_ref keys on override maps.

        * ``hosts`` — keep only valid HostProfile dicts (via hosts.parse_hosts_map).
        * ``host_section_expanded`` — bool map; drop non-str keys / non-bool values.
        * ``remote_health_interval_sec`` — int >= 0; default 30 if garbage.
        * Override maps (harness/provider/model) — normalize to project_ref keys.
        """
        from hosts import (
            parse_hosts_map, hosts_to_settings_dict, migrate_override_map,
            LOCALHOST_ID,
        )
        parsed = parse_hosts_map(self.hosts)
        self.hosts = hosts_to_settings_dict(parsed)

        if not isinstance(self.host_section_expanded, dict):
            self.host_section_expanded = {}
        else:
            cleaned = {}
            for k, v in self.host_section_expanded.items():
                if isinstance(k, str) and isinstance(v, bool):
                    cleaned[k] = v
            self.host_section_expanded = cleaned

        try:
            iv = int(self.remote_health_interval_sec)
            if iv < 0:
                iv = 30
            self.remote_health_interval_sec = iv
        except (TypeError, ValueError):
            self.remote_health_interval_sec = 30

        self.harness_overrides = migrate_override_map(self.harness_overrides)
        self.provider_overrides = migrate_override_map(self.provider_overrides)
        self.model_pins = migrate_override_map(self.model_pins)
        self._normalize_harness_axis_memory()

        if LOCALHOST_ID not in self.host_section_expanded:
            self.host_section_expanded[LOCALHOST_ID] = True

        # Migrate expand bools → section mode when mode map is empty/missing keys.
        if not isinstance(self.host_section_mode, dict):
            self.host_section_mode = {}
        cleaned_modes = {}
        for k, v in self.host_section_mode.items():
            if isinstance(k, str) and v in ('all', 'active', 'hidden'):
                cleaned_modes[k] = v
        self.host_section_mode = cleaned_modes
        for hid, expanded in self.host_section_expanded.items():
            if isinstance(hid, str) and hid not in self.host_section_mode:
                self.host_section_mode[hid] = 'all' if expanded else 'hidden'
        if LOCALHOST_ID not in self.host_section_mode:
            self.host_section_mode[LOCALHOST_ID] = 'all'

    def _normalize_harness_axis_memory(self) -> None:
        """Normalize ``harness_axis_memory`` shape and project_ref outer keys.

        Outer keys → project_ref form. Inner must be ``{harness_id: entry}``
        dicts. Entry may carry ``provider`` (str, including ``''``) and/or
        ``model`` (non-empty str). Malformed layers drop silently.
        """
        from hosts import normalize_override_key
        raw = self.harness_axis_memory
        if not isinstance(raw, dict):
            self.harness_axis_memory = {}
            return
        out: dict = {}
        for key, harness_map in raw.items():
            if not isinstance(key, str) or not key:
                continue
            if not isinstance(harness_map, dict):
                continue
            ref = normalize_override_key(key)
            cleaned_harnesses = out.get(ref, {})
            if not isinstance(cleaned_harnesses, dict):
                cleaned_harnesses = {}
            for harness_id, entry in harness_map.items():
                if not isinstance(harness_id, str) or not harness_id:
                    continue
                if not isinstance(entry, dict):
                    continue
                clean: dict = {}
                if 'provider' in entry and isinstance(entry['provider'], str):
                    clean['provider'] = entry['provider']
                mid = entry.get('model')
                if isinstance(mid, str) and mid:
                    clean['model'] = mid
                cleaned_harnesses[harness_id] = clean
            out[ref] = cleaned_harnesses
        self.harness_axis_memory = out

    def host_profiles(self) -> dict:
        """Return ``{id: HostProfile}`` for configured remotes (not localhost)."""
        from hosts import parse_hosts_map
        return parse_hosts_map(self.hosts)

    def section_mode(self, host_id: str) -> str:
        """``all`` | ``active`` | ``hidden`` for a host section (default ``all``)."""
        if not isinstance(self.host_section_mode, dict):
            return 'all'
        mode = self.host_section_mode.get(host_id, 'all')
        return mode if mode in ('all', 'active', 'hidden') else 'all'

    def set_section_mode(self, host_id: str, mode: str) -> None:
        if mode not in ('all', 'active', 'hidden'):
            mode = 'all'
        if not isinstance(self.host_section_mode, dict):
            self.host_section_mode = {}
        self.host_section_mode[host_id] = mode
        # Keep legacy expand map in sync for older readers.
        if not isinstance(self.host_section_expanded, dict):
            self.host_section_expanded = {}
        self.host_section_expanded[host_id] = mode != 'hidden'

    def section_expanded(self, host_id: str) -> bool:
        """Whether the sidebar section for host_id shows any projects."""
        return self.section_mode(host_id) != 'hidden'

    def set_section_expanded(self, host_id: str, expanded: bool) -> None:
        """Legacy API: map bool expand onto all/hidden (preserves active)."""
        if expanded:
            if self.section_mode(host_id) == 'hidden':
                self.set_section_mode(host_id, 'all')
        else:
            self.set_section_mode(host_id, 'hidden')

    def save(self, path: str | None = None) -> None:
        if path is None:
            path = DEFAULT_SETTINGS_PATH
        dir_path = os.path.dirname(os.path.abspath(path))
        os.makedirs(dir_path, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=dir_path, suffix='.tmp')
        try:
            payload = asdict(self)
            # Old-app interop (round 6): a still-running pre-round-5 instance
            # keeps ``model_default`` as a real field and rewrites this file
            # from its (stale) memory on every save. Mirroring claude's
            # current default keeps that field consistent for it — and a
            # stale value can no longer resurrect a cleared claude default
            # through the one-shot load migration. Other harnesses' defaults
            # have no legacy key; an old save drops them (grok's default
            # self-heals to native — the safe direction; see CHANGELOG).
            pd = payload.get('provider_defaults')
            payload['model_default'] = \
                pd.get('claude', '') if isinstance(pd, dict) else ''
            with os.fdopen(fd, 'w') as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, path)
            # settings.json holds provider API keys in cleartext — keep it private.
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise


# ── Per-harness axis memory (provider/model pins) ─────────────────────────────
# Flat provider_overrides / model_pins remain runtime SoT. On harness leave, the
# owned axis is snapshotted into harness_axis_memory; on return, that axis is
# restored into the flat maps (the other axis is cleared for the project).

# Hardcoded to avoid circular imports with harnesses.ADAPTERS. Unknown ids own
# no axis (see apply_project_axes). Grok owns BOTH axes since 2026-10-05
# (custom provider env + explicit -m model); claude owns provider; opencode/
# kimi own model only.
_PROVIDER_AXIS_HARNESSES = frozenset({'claude', 'grok'})
_MODEL_AXIS_HARNESSES = frozenset({'grok', 'opencode', 'kimi'})


def snapshot_project_axes(settings: 'Settings', project_path: str,
                          host_id: str = 'localhost',
                          harness_id: str = '') -> dict:
    """Capture the axes this harness *owns* from flat provider/model maps.

    Ownership-filtered (matches apply_project_axes):
      * ``claude`` — snapshot ``provider`` only (omit model even if pinned)
      * ``grok`` — snapshot ``provider`` AND ``model``
      * ``opencode`` / ``kimi`` — snapshot ``model`` only
        (omit provider even if overridden)
      * unknown harness id — empty dict (nothing ownership-scoped)

    Encoding (lazy keys):
      * no provider_overrides key → omit ``provider`` (follow the harness's
        provider default)
      * provider_overrides == ''  → ``"provider": ""`` (explicit native)
      * provider_overrides == id  → ``"provider": id``
      * no model_pins key / empty → omit ``model``
      * model_pins set            → ``"model": id``
    """
    from hosts import lookup_override, LOCALHOST_ID
    hid = host_id or LOCALHOST_ID
    entry: dict = {}
    if harness_id in _PROVIDER_AXIS_HARNESSES:
        po = settings.provider_overrides if isinstance(
            settings.provider_overrides, dict) else None
        val, found = lookup_override(po, hid, project_path)
        if found and isinstance(val, str):
            entry['provider'] = val
    if harness_id in _MODEL_AXIS_HARNESSES:
        mp = settings.model_pins if isinstance(
            settings.model_pins, dict) else None
        val, found = lookup_override(mp, hid, project_path)
        if found and isinstance(val, str) and val:
            entry['model'] = val
    # else: unknown harness → empty snapshot
    return entry


def _dual_pop_override_maps(settings: 'Settings', project_path: str,
                            host_id: str) -> tuple[dict, dict, str]:
    """Return (provider_overrides, model_pins, ref) after dual-popping path+ref."""
    from hosts import override_key, LOCALHOST_ID
    hid = host_id or LOCALHOST_ID
    ref = override_key(project_path, hid)
    po = dict(settings.provider_overrides) if isinstance(
        settings.provider_overrides, dict) else {}
    mp = dict(settings.model_pins) if isinstance(
        settings.model_pins, dict) else {}
    po.pop(ref, None)
    po.pop(project_path, None)
    mp.pop(ref, None)
    mp.pop(project_path, None)
    return po, mp, ref


def apply_project_axes(settings: 'Settings', project_path: str, host_id: str,
                       harness_id: str, memory_entry) -> None:
    """Apply a harness memory entry into flat provider/model maps.

    Ownership (today):
      * ``claude`` — restore provider_overrides only; clear model_pins
      * ``grok`` — restore provider_overrides AND model_pins
      * ``opencode`` / ``kimi`` — restore model_pins only; clear
        provider_overrides
      * unknown harness id — clear both axes; do not restore from memory
      * missing / empty memory → clear both pins for the project

    Always writes via ``override_key``; dual-pops bare path + ref.
    Mutates *settings* in place; does not save.
    """
    po, mp, ref = _dual_pop_override_maps(settings, project_path, host_id)
    mem = memory_entry if isinstance(memory_entry, dict) else {}
    if harness_id in _PROVIDER_AXIS_HARNESSES:
        if 'provider' in mem and isinstance(mem['provider'], str):
            po[ref] = mem['provider']
    if harness_id in _MODEL_AXIS_HARNESSES:
        mid = mem.get('model')
        if isinstance(mid, str) and mid:
            mp[ref] = mid
    # else: unknown harness — leave both maps cleared (no restore)
    settings.provider_overrides = po
    settings.model_pins = mp


def remember_and_switch_axes(settings: 'Settings', project_path: str,
                             host_id: str, old_harness: str,
                             new_harness: str) -> None:
    """Snapshot flat axes under *old_harness*; apply *new_harness* memory.

    Snapshot is ownership-scoped to the harness being left. If
    ``old_harness == new_harness``, no-op (caller may still update
    harness_overrides). Mutates *settings* in place; does not save.
    """
    if old_harness == new_harness:
        return
    from hosts import override_key, LOCALHOST_ID
    hid = host_id or LOCALHOST_ID
    ref = override_key(project_path, hid)

    if not isinstance(settings.harness_axis_memory, dict):
        settings.harness_axis_memory = {}
    mem_root = settings.harness_axis_memory

    # Prefer canonical ref; fall back to bare path (legacy) then migrate.
    proj_mem = mem_root.get(ref)
    if not isinstance(proj_mem, dict):
        proj_mem = mem_root.get(project_path)
        if not isinstance(proj_mem, dict):
            proj_mem = {}
        elif project_path != ref:
            mem_root.pop(project_path, None)
    proj_mem = dict(proj_mem)

    snap = snapshot_project_axes(
        settings, project_path, hid, harness_id=old_harness)
    proj_mem[old_harness] = snap
    mem_root[ref] = proj_mem
    if project_path != ref:
        mem_root.pop(project_path, None)
    settings.harness_axis_memory = mem_root

    new_entry = proj_mem.get(new_harness)
    if not isinstance(new_entry, dict):
        new_entry = {}
    apply_project_axes(settings, project_path, hid, new_harness, new_entry)


def scrub_provider_from_axis_memory(settings: 'Settings',
                                    provider_id: str) -> None:
    """Drop ``provider`` fields equal to *provider_id* from harness_axis_memory.

    Used when a custom provider is deleted so stale memory cannot resurrect it.
    """
    if not provider_id or not isinstance(settings.harness_axis_memory, dict):
        return
    for harness_map in settings.harness_axis_memory.values():
        if not isinstance(harness_map, dict):
            continue
        for entry in harness_map.values():
            if isinstance(entry, dict) and entry.get('provider') == provider_id:
                entry.pop('provider', None)