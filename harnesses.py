"""Harness adapter seam — ProjectMan's pluggable coding-harness backend.

ProjectMan owns four contracts (status, sessions, spawn, model); each harness
adapter translates its harness's native mechanisms onto them. This module is the
spawn + sessions seam: an ``HarnessAdapter`` declares its capabilities and turns a
``(settings, project, mode)`` request into a concrete ``SpawnPlan`` (argv + env)
that ``terminal.py`` executes below the line, unchanged.

Shipped first-class adapters: ``ClaudeAdapter``, ``OpencodeAdapter``,
``GrokAdapter``, and ``KimiAdapter``. The module is pure (no GTK, like
``zellij.py``/``session.py``) so it is fully unit-testable headless; golden
tests pin spawn argv/env/zellij strings.

Design source: docs/superpowers/specs/2026-06-09-llm-agnostic-agents-design.md
(Part I, "Architecture: four contracts" + "HarnessAdapter protocol").
"""
import os
import re
import shlex
from dataclasses import dataclass


# Install locations used by official harness installers (often only added to
# interactive ``.bashrc``, so a GUI-launched ProjectMan process never sees them
# until restart — and a newly installed harness is invisible until then).
# Prepended to PATH for local spawns + doctor so bare names (``kimi``, ``grok``,
# …) resolve without requiring the user to re-login. Order is search priority.
HARNESS_USER_BIN_DIRS = (
    '~/.kimi-code/bin',
    '~/.opencode/bin',
    '~/.grok/bin',
    '~/.local/bin',
    '~/.npm-global/bin',
    '~/bin',
)

# ProjectMan-owned bin dir (shims only — never writes into harness install trees).
PM_BIN_REL = '.ProjectMan/bin'

# Zellij 0.44 reattach shim: Kimi renames its process title to ``kimi-co`` while
# the binary is ``kimi``; suspended panes re-exec the title. Lives under PM_BIN.
KIMI_CO_SHIM_NAME = 'kimi-co'

_KIMI_CO_SHIM_BODY = '''#!/bin/bash
# ProjectMan-owned shim — do not put this in ~/.kimi-code (not our tree).
# Zellij reattach runs command="kimi-co"; the real CLI is "kimi".
set -euo pipefail
if [[ -n "${KIMI_REAL_BIN:-}" && -x "${KIMI_REAL_BIN}" ]]; then
  exec "${KIMI_REAL_BIN}" "$@"
fi
# Prefer standard install locations, then PATH "kimi" (not this shim).
for c in \\
  "${HOME}/.kimi-code/bin/kimi" \\
  "${HOME}/.local/bin/kimi"
do
  if [[ -x "$c" ]]; then
    exec "$c" "$@"
  fi
done
# PATH lookup excluding this script's directory (avoid recursion).
_here=$(cd "$(dirname "$0")" && pwd)
IFS=:
for d in $PATH; do
  [[ -z "$d" || "$d" == "$_here" ]] && continue
  if [[ -x "$d/kimi" ]]; then
    exec "$d/kimi" "$@"
  fi
done
echo "ProjectMan: kimi not found (kimi-co shim; install Kimi Code or fix PATH)" >&2
exit 127
'''


def projectman_bin_dir(*, home=None):
    """Absolute ``~/.ProjectMan/bin`` (created on demand by ensure helpers)."""
    h = home if home is not None else os.path.expanduser('~')
    return os.path.join(h, '.ProjectMan', 'bin')


def harness_user_bin_dirs(*, home=None):
    """Absolute existing dirs from ``HARNESS_USER_BIN_DIRS`` (skip missing).

    ``home`` overrides ``~`` for tests. Never raises. Does **not** include
    ProjectMan's own bin (see :func:`with_harness_path` / PM shims).
    """
    out = []
    for raw in HARNESS_USER_BIN_DIRS:
        if home is not None and raw.startswith('~/'):
            path = os.path.join(home, raw[2:])
        elif home is not None and raw == '~':
            path = home
        else:
            path = os.path.expanduser(raw)
        try:
            if os.path.isdir(path):
                out.append(path)
        except OSError:
            continue
    return out


def with_harness_path(env=None, *, home=None):
    """Return a copy of *env* (or ``os.environ``) with bin dirs on PATH.

    Prepends, in order (idempotent):

    1. ProjectMan's own ``~/.ProjectMan/bin`` (PM shims, e.g. ``kimi-co``)
    2. Harness installer dirs that exist (``~/.kimi-code/bin``, …)

    Never raises. Does not write into harness install trees.
    """
    base = dict(env) if env is not None else dict(os.environ)
    existing = base.get('PATH', '') or ''
    parts = [p for p in existing.split(os.pathsep) if p]
    seen = set(parts)
    prefix = []
    # PM bin first so our shims win over a missing harness-tree name.
    pm_bin = projectman_bin_dir(home=home)
    try:
        if os.path.isdir(pm_bin) and pm_bin not in seen:
            prefix.append(pm_bin)
            seen.add(pm_bin)
    except OSError:
        pass
    for d in harness_user_bin_dirs(home=home):
        if d not in seen:
            prefix.append(d)
            seen.add(d)
    if prefix:
        base['PATH'] = os.pathsep.join(prefix + parts) if parts else os.pathsep.join(prefix)
    return base


def ensure_kimi_co_shim(*, home=None):
    """Write ProjectMan-owned ``kimi-co`` → real ``kimi`` launcher shim.

    Wholly under ``~/.ProjectMan/bin`` — does **not** modify ``~/.kimi-code``
    or any harness install. Safe if kimi is installed later: the shim resolves
    ``kimi`` at exec time.

    Idempotent; never raises. Returns the shim path when written/present, else ''.
    """
    try:
        bindir = projectman_bin_dir(home=home)
        os.makedirs(bindir, exist_ok=True)
        shim = os.path.join(bindir, KIMI_CO_SHIM_NAME)
        body = _KIMI_CO_SHIM_BODY
        # Rewrite if missing or content drifted (keep shim behavior current).
        cur = ''
        try:
            with open(shim, 'r', encoding='utf-8') as f:
                cur = f.read()
        except OSError:
            pass
        if cur != body:
            with open(shim, 'w', encoding='utf-8') as f:
                f.write(body)
        os.chmod(shim, 0o755)
        return shim
    except OSError:
        return ''


def ensure_process_harness_path(*, home=None):
    """Mutate ``os.environ['PATH']`` so this process can resolve harness binaries.

    Called once at app startup so doctor / any PATH-based lookup sees the same
    bins as a shell that sourced the installers' ``.bashrc`` snippets. Also
    ensures the PM-owned ``kimi-co`` zellij reattach shim exists. Safe to call
    repeatedly (idempotent). Returns the new PATH string.
    """
    ensure_kimi_co_shim(home=home)
    env = with_harness_path(os.environ, home=home)
    os.environ['PATH'] = env.get('PATH', '')
    return os.environ['PATH']


@dataclass
class HarnessCaps:
    """What an adapter's agent supports. The UI degrades feature-by-feature
    on these flags rather than gating whole agents."""
    continue_: bool = False     # resume the most recent conversation
    resume_by_id: bool = False  # resume a specific session id
    sessions: bool = False      # per-project session enumeration (history expander)
    rich_status: bool = False   # lifecycle events → live status dots
    model_select: bool = False  # per-project model is meaningful
    headless_json: bool = False # `-p`-style structured output (PAA-relevant)
    # Headless *resume* (chat sessions by id) is a stronger claim than
    # headless_json. Set True only after the adapter's headless_plan implements
    # session_id resume and it has been verified against the installed binary.
    headless_chat: bool = False
    # Continue-fallback policy (M-P3.3): when continue (`-c`) finds nothing to
    # resume, does the wrapper fall back to a fresh session? The decision is the
    # ADAPTER's, not the wrapper's hardcode — a harness whose continue exits
    # non-zero for reasons OTHER than "nothing to continue" (a bad flag, an auth
    # error) must be able to refuse the fresh fallback so a resume error doesn't
    # silently launch a fresh harness. claude/opencode exit 1 cleanly on
    # nothing-to-continue, so they keep the fallback (True). Grok's
    # nothing-to-continue behavior is a bench UNKNOWN and plugs in here once
    # probed.
    continue_falls_back_to_fresh: bool = True


@dataclass
class SessionRef:
    """A restorable past session. ``id`` is opaque and adapter-interpreted."""
    id: str
    title: str
    last_active: int


@dataclass
class SpawnPlan:
    """A concrete spawn request: argv + optional env override + fallback note.

    ``env`` is ``None`` to inherit the parent environment unchanged (the native
    path); a dict to override it (e.g. Claude provider env injection).
    ``fallback_reason`` is a human-readable string when the adapter wanted a
    richer spawn but degraded (e.g. provider unavailable → native), for the UI
    to surface; ``None`` otherwise.
    """
    argv: list
    env: dict | None = None
    fallback_reason: str | None = None


@dataclass
class HeadlessPlan:
    """One-shot headless invocation: argv + env + cwd + timeout.

    Used by PAA AI scans and the headless chat-turn primitive. ``env`` is
    ``None`` to inherit the parent environment; a dict overrides it (e.g.
    Claude provider injection via ``models.build_spawn_env``). ``cwd`` of
    ``None`` means the runner should use its default PAA working directory.
    ``fallback_reason`` is optional adapter-level degradation notes (distinct
    from resolution-policy fallback in ``paa_headless.resolve_headless_adapter``).
    """
    argv: list
    env: dict | None = None          # None = inherit parent env
    cwd: str | None = None
    timeout: int = 30
    fallback_reason: str | None = None


class HeadlessPolicyError(Exception):
    """Non-legacy tool policy cannot be expressed without guessing argv."""


@dataclass
class HeadlessResult:
    """Normalized headless outcome, any harness."""
    text: str | None                 # None on failure
    tokens: int = 0                  # input+output, 0 when unknown
    session_id: str | None = None    # for chat resume; None when n/a
    error: str | None = None         # human-readable failure note
    # Set when resolution fell back to another harness. Stays off ``error``
    # so a successful reply can still show the reason to the phone.
    fallback_reason: str | None = None
    # Structured denied-tool / question object from harness JSON, if the
    # payload actually has one. Never scraped out of reply prose.
    question: dict | None = None


# Claude tier aliases used when resolving ``--model`` for headless scans/chat
# under a custom provider (same set as paa_haiku / paa_card_window).
_HEADLESS_TIER_ALIASES = frozenset(('haiku', 'sonnet', 'opus', 'fable', 'subagent'))


def _default_headless_plan(self, prompt, settings, project_path, *,
                           session_id=None, model=None,
                           tool_policy='legacy', timeout=None):
    """Default adapter headless plan: not implemented.

    Returns ``None`` so resolution falls back to claude (or no-ops). Custom
    adapters override this; builtins without a verified headless argv keep
    this default.
    """
    return None


_default_headless_plan.__headless_default__ = True  # type: ignore[attr-defined]


def _default_parse_headless_output(self, stdout: str):
    """Default headless stdout parser — override per harness JSON shape."""
    return HeadlessResult(text=None, error='headless parse not implemented')


_default_parse_headless_output.__headless_default__ = True  # type: ignore[attr-defined]


def permission_modes_in_help(help_text: str) -> set[str]:
    """Mode names advertised next to ``--permission-mode`` in a ``--help`` blob.

    Looks only at the window that starts at that flag, so a stray ``plan``
    elsewhere in the help does not count. Returns an empty set when the flag
    itself is absent.
    """
    import re
    if not help_text or '--permission-mode' not in help_text:
        return set()
    idx = help_text.find('--permission-mode')
    window = help_text[idx:idx + 700]
    modes = set(re.findall(r'"([A-Za-z0-9_-]+)"', window))
    bracket = re.search(r'\[possible values:([^\]]+)\]', window)
    if bracket:
        for part in bracket.group(1).split(','):
            name = part.strip()
            if name:
                modes.add(name)
    return modes


def policy_argv_from_help(tool_policy: str, help_text: str):
    """Map ``plan`` / ``armed`` onto ``--permission-mode`` using help text.

    Returns ``(extra_argv, error)``. ``error`` names the missing flag when
    the help text does not show that spelling. Never emits ``--always-approve``,
    ``bypassPermissions``, or ``dontAsk``.
    """
    if tool_policy in (None, '', 'legacy'):
        return [], None
    modes = permission_modes_in_help(help_text)
    if tool_policy == 'plan':
        if 'plan' in modes:
            return ['--permission-mode', 'plan'], None
        return [], 'missing flag --permission-mode plan'
    if tool_policy == 'armed':
        for spelling in ('acceptEdits', 'accept-edits'):
            if spelling in modes:
                return ['--permission-mode', spelling], None
        return [], 'missing flag --permission-mode acceptEdits'
    return [], f'unknown tool_policy {tool_policy!r}'


_claude_help_cache: dict[str, str] = {}


def read_claude_help(binary: str) -> str:
    """Return ``claude --help`` text (stdout and stderr). Empty on failure.

    Cached per binary for the process. Tests that need a different blob patch
    this function.
    """
    import subprocess
    cached = _claude_help_cache.get(binary)
    if cached is not None:
        return cached
    try:
        proc = subprocess.run(
            [binary, '--help'],
            capture_output=True,
            text=True,
            timeout=20,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ''
    text = (proc.stdout or '') + '\n' + (proc.stderr or '')
    _claude_help_cache[binary] = text
    return text


def structured_question(payload):
    """Return a structured question/denied-tool object, or None.

    Only explicit dict fields count. Reply prose is not inspected.
    """
    if not isinstance(payload, dict):
        return None
    for key in ('denied_tool', 'question'):
        val = payload.get(key)
        if isinstance(val, dict):
            return val
    return None


def _headless_model_flag(settings, project_path, model, *, model_select):
    """``['-m', model]`` for non-claude headless plans, else ``[]``.

    When *model* is None, uses ``settings.effective_model(project_path)`` —
    the same resolution interactive ``spawn_plan`` uses (not claude tier
    aliases). Empty model → no flag (harness native default).
    """
    if model is None:
        path = '' if project_path is None else (project_path or '')
        try:
            model = settings.effective_model(path)
        except Exception:
            model = ''
    model = (model or '').strip() if isinstance(model, str) else ''
    if model and model_select:
        return ['-m', model]
    return []


def _is_default_headless_plan(meth) -> bool:
    """True when *meth* is (or wraps) the default stub ``_default_headless_plan``.

    ``types.MethodType`` wrappers expose the underlying function as
    ``__func__``; both the wrapper and the function may carry
    ``__headless_default__`` (set on the unbound default).
    """
    if meth is None:
        return False
    if getattr(meth, '__headless_default__', False):
        return True
    func = getattr(meth, '__func__', None)
    if func is not None and getattr(func, '__headless_default__', False):
        return True
    return False


def adapter_implements_headless(adapter) -> bool:
    """True when *adapter* can produce a real headless plan (not the stub).

    Policy for resolve: ``caps.headless_json`` alone is not enough — an adapter
    may claim the flag while still using the default stub plan. Requiring a
    non-default ``headless_plan`` prevents pretending stub adapters work.
    Builtins (claude/opencode/grok/kimi) all ship real plans after W5.

    Instance overrides are honored: if ``adapter.__dict__`` has a callable
    ``headless_plan`` that is not the default stub, that counts as implemented
    even when the class still has the stub (or no method). Bound default stubs
    attached by ``register_adapter`` (``__headless_default__``) do **not**
    count — so customs without a real plan still fall back to claude.
    """
    if adapter is None:
        return False
    caps = getattr(adapter, 'caps', None)
    if caps is None or not getattr(caps, 'headless_json', False):
        return False

    # Prefer a real instance attribute over the class (allows per-instance
    # plans without subclassing). Skip default stubs either way.
    inst_dict = getattr(adapter, '__dict__', None) or {}
    if 'headless_plan' in inst_dict:
        meth = inst_dict['headless_plan']
        if not callable(meth) or _is_default_headless_plan(meth):
            return False
        return True

    meth = getattr(type(adapter), 'headless_plan', None)
    if meth is None or not callable(meth):
        return False
    if _is_default_headless_plan(meth):
        return False
    return True


# ---------------------------------------------------------------------------
# Spawn-wrapper builders (pure string/argv construction; generalize the
# claude-specific wrappers currently hardcoded in terminal.py).
# ---------------------------------------------------------------------------

def build_continue_wrapper(continue_argv, fresh_argv, *, fallback=True):
    """Wrap a continue-then-fresh fallback in a bash trap/exit-code guard.

    Generalizes the wrapper currently hardcoded in ``terminal.py:spawn_claude``.
    It runs ``continue_argv`` (e.g. ``claude -c``); if that exits non-zero for a
    *non-signal* reason (claude -c exits 1 when there is no history to resume),
    it ``exec``s ``fresh_argv`` (e.g. ``claude``). Two guards keep PM's
    SIGTERM/SIGHUP from accidentally respawning a fresh harness:

      * the exit-code test rejects signal kills (status > 128);
      * the ``trap 'exit 143' TERM HUP`` rejects the graceful-but-nonzero case
        where the harness catches the signal and cleanly returns 1-128. Without
        the trap that case slips past the exit-code test and bash exec's a fresh
        agent that never saw the signal, leaving the project stuck "active".

    ``fallback`` is the ADAPTER's continue-fallback policy (M-P3.3,
    ``HarnessCaps.continue_falls_back_to_fresh``): when False the wrapper runs the
    continue command alone (still under the signal trap) and NEVER exec's fresh —
    for a harness whose non-zero exit doesn't reliably mean "nothing to continue".

    For claude's argvs (``continue_argv=[bin, '-c']``, ``fresh_argv=[bin]``) with
    the default ``fallback=True`` the returned list is byte-identical to the
    pre-refactor wrapper — pinned by the golden test. Returns a
    ``['bash', '-c', <script>]`` argv list.
    """
    cont = shlex.join(continue_argv)
    if not fallback:
        return ['bash', '-c', f"trap 'exit 143' TERM HUP; exec {cont}"]
    fresh = shlex.join(fresh_argv)
    return ['bash', '-c',
            f"trap 'exit 143' TERM HUP; {cont}; s=$?; "
            f'[ "$s" -gt 0 ] && [ "$s" -le 128 ] && exec {fresh}']


def build_zellij_continue_command(continue_argv, fresh_argv, *, fallback=True):
    """Shell command line the zellij init pane runs to continue-or-start.

    Generalizes the hardcoded ``claude -c || claude``. The per-session flag file
    now CONTAINS this string and the wrapper execs it, so any harness's continue
    command rides the same path. ``fallback`` is the adapter's continue-fallback
    policy (M-P3.3): when False the command is the continue command ALONE — no
    ``|| <fresh>`` tail — so a resume error doesn't silently launch a fresh
    agent. For claude's argvs with the default ``fallback=True`` the result is
    ``'claude -c || claude'`` — byte-identical to today (golden-pinned).
    """
    cont = shlex.join(continue_argv)
    if not fallback:
        return cont
    return f'{cont} || {shlex.join(fresh_argv)}'


# Resume flag tokens across shipped adapters (flag, then session id).
# Claude: --resume; Kimi: -S / --session; OpenCode: -s; Grok: -r.
_RESUME_FLAGS = frozenset(('--resume', '--session', '-S', '-s', '-r'))


def _extract_model_flags(argv):
    """Return ``['-m'|--model, value, …]`` pairs from a direct (non-bash) argv."""
    out = []
    i = 0
    while i < len(argv):
        if argv[i] in ('-m', '--model') and i + 1 < len(argv):
            out.extend([argv[i], argv[i + 1]])
            i += 2
        else:
            i += 1
    return out


def _extract_model_flags_from_script(script: str):
    """Best-effort ``-m <model>`` / ``--model <model>`` from a bash wrapper body."""
    if not script:
        return []
    # Match the first model flag; harnesses only ever pass one.
    m = re.search(r'(?:^|[\s;])(-m|--model)\s+(\S+)', script)
    if not m:
        return []
    val = m.group(2).strip('\'"')
    if not val:
        return []
    return [m.group(1), val]


def _extract_resume(argv):
    """Return ``(flag, session_id)`` for a resume spawn, or None.

    Scans for known resume flags with a following id. Does not treat bare
    ``-c`` (continue) as resume.
    """
    for i, tok in enumerate(argv):
        if tok in _RESUME_FLAGS and i + 1 < len(argv):
            sid = argv[i + 1]
            if sid and not sid.startswith('-'):
                return tok, sid
    return None


def rebuild_remote_spawn_argv(
    argv,
    *,
    remote_bin,
    adapter_id='',
    continue_falls_back_to_fresh=True,
):
    """Rebuild a local spawn argv for a remote host binary (SSH rewrite).

    Local plans often embed an absolute local binary path; remotes must use the
    host's binary (PATH name or host override). This preserves:

      * resume flags + session id (``--resume``, ``-S``, ``--session``, ``-s``,
        ``-r``) — not just Claude's ``--resume``
      * ``-m`` / ``--model`` pairs (from direct argv or inside a bash continue
        wrapper script)
      * continue mode (bash wrapper or bare ``-c``) via
        :func:`build_continue_wrapper` with the adapter's fallback policy
      * grok's ``--cwd .`` pin

    Pure; never raises on odd shapes (falls back to ``[remote_bin, …]``).
    """
    mode_argv = list(argv) if argv else []
    grok_cwd = ['--cwd', '.'] if adapter_id == 'grok' else []

    # Model flags: direct tokens, or scrape from bash -c script body.
    if mode_argv and mode_argv[0] == 'bash' and len(mode_argv) >= 3:
        model_flags = _extract_model_flags_from_script(mode_argv[2])
    else:
        model_flags = _extract_model_flags(mode_argv)

    base = [remote_bin, *grok_cwd, *model_flags]
    fallback = bool(continue_falls_back_to_fresh)

    # Continue via bash trap wrapper.
    if mode_argv and mode_argv[0] == 'bash' and len(mode_argv) >= 3:
        return build_continue_wrapper(
            [*base, '-c'], list(base), fallback=fallback,
        )

    # Resume by id (any shipped harness flag).
    resume = _extract_resume(mode_argv)
    if resume is not None:
        flag, sid = resume
        return [*base, flag, sid]

    # Bare continue: `-c` present as a flag after the binary (not bash -c).
    if any(tok == '-c' for tok in mode_argv[1:]):
        return build_continue_wrapper(
            [*base, '-c'], list(base), fallback=fallback,
        )

    # Fresh (or unrecognized shape → bare binary + model).
    return list(base)


# Generalized zellij shell wrapper. Unlike the pre-refactor script it does NOT
# hardcode `claude -c || claude`; it reads the per-session flag file's content
# and execs it, so each harness supplies its own continue command (written into
# the flag by terminal.py at session-create time). Realized behavior for claude
# is identical — the flag content is `claude -c || claude`, eval'd in the same
# initial pane — which the golden/behavioral tests pin.
_ZELLIJ_WRAPPER_SCRIPT = (
    '#!/bin/bash\n'
    'REAL_SHELL="${ZELLIJ_REAL_SHELL:-/bin/bash}"\n'
    'INIT_FILE="${HOME}/.ProjectMan/.zellij-init-${ZELLIJ_SESSION_NAME}"\n'
    'if [ -f "$INIT_FILE" ]; then\n'
    '    CMD="$(cat "$INIT_FILE")"\n'
    '    rm -f "$INIT_FILE"\n'
    '    eval "$CMD"\n'
    '    exit 0\n'
    'fi\n'
    'exec "$REAL_SHELL" "$@"\n'
)


def build_zellij_wrapper_script():
    """Return the generalized zellij init wrapper script (harness-independent).

    The script reads the per-session flag file, removes it, and execs its
    content. ``terminal.py`` writes the harness's continue command (from
    ``build_zellij_continue_command``) into that flag. Kept as a function (not a
    bare constant) so callers import a stable seam.
    """
    return _ZELLIJ_WRAPPER_SCRIPT


# ---------------------------------------------------------------------------
# ClaudeAdapter — backend #0, wraps today's behavior exactly.
# ---------------------------------------------------------------------------

class ClaudeAdapter:
    """The Claude Code adapter: full capabilities, the default backend.

    Spawn modes:
      * ``fresh``    — ``claude``
      * ``continue`` — ``claude -c`` with the trap/fallback wrapper
      * ``resume``   — ``claude --resume <session_id>``

    The binary is ``settings.resolved_claude_binary`` (honoring the
    ``claude_binary`` legacy key and its ``agents['claude']['binary']``
    migration). The env half delegates to ``models.build_spawn_env``: custom
    providers get direct ollama-style ``ANTHROPIC_*`` injection (no ccr sidecar).
    """
    id = 'claude'
    display_name = 'Claude Code'
    # M-UX.10 (C7): shown in the one-shot toast when a spawn fails because the
    # binary isn't installed — a recovery path, not a raw bash error.
    install_hint = 'Install from claude.ai/code'
    install_command = 'curl -fsSL https://claude.ai/install.sh | bash'
    caps = HarnessCaps(
        continue_=True,
        resume_by_id=True,
        sessions=True,
        rich_status=True,
        model_select=True,
        headless_json=True,
        # Resume via ``claude -p --resume <id>`` verified against installed
        # ``claude --help`` (``-r, --resume [value]``) on 2026-08-05.
        headless_chat=True,
    )

    def __init__(self):
        # HistoryReader lives in model.py this phase (it imports no GTK at the
        # class level, but model.py does import gi at module scope, so we defer
        # the import to list_sessions to keep harnesses.py headless-importable).
        self._history = None

    # --- spawn contract ---------------------------------------------------

    def _binary(self, settings):
        return settings.resolved_claude_binary

    def fresh_argv(self, settings):
        return [self._binary(settings)]

    def continue_argv(self, settings):
        return [self._binary(settings), '-c']

    def resume_argv(self, settings, session_id):
        return [self._binary(settings), '--resume', session_id]

    def spawn_plan(self, settings, project, mode, session_id=None):
        """Build the ``SpawnPlan`` for a spawn request.

        ``mode`` is ``fresh`` | ``continue`` | ``resume``. Env is delegated to
        ``models.build_spawn_env`` (custom provider or native).
        """
        if mode == 'resume':
            if not session_id:
                raise ValueError("resume mode requires a session_id")
            argv = self.resume_argv(settings, session_id)
        elif mode == 'fresh':
            argv = self.fresh_argv(settings)
        elif mode == 'continue':
            argv = build_continue_wrapper(
                self.continue_argv(settings), self.fresh_argv(settings),
                fallback=self.caps.continue_falls_back_to_fresh,
            )
        else:
            raise ValueError(f"unknown spawn mode: {mode!r}")

        from models import build_spawn_env
        env, reason = build_spawn_env(settings, project.path)
        return SpawnPlan(argv=argv, env=env, fallback_reason=reason)

    # --- headless contract (PAA scans + chat_turn) -------------------------

    def headless_plan(self, prompt, settings, project_path, *,
                      session_id=None, model=None,
                      tool_policy='legacy', timeout=None):
        """Build a one-shot headless ``claude -p`` invocation.

        Stateless scan argv (no session_id) matches the historical
        ``paa_haiku._run_scan_model`` shape byte-for-byte::

            [bin, '-p', '--model', m, '--output-format', 'json', prompt]

        With ``session_id``, inserts ``--resume <id>`` after ``-p`` (flag
        verified via ``claude --help``). Provider env reuses
        ``models.build_spawn_env``; when *model* is a tier alias under a custom
        provider it is resolved via ``resolve_tier_model``.

        ``project_path is None`` keeps the back-compat path (native inherit,
        no env injection) used by older tests. ``project_path=''`` means the
        global default provider.
        """
        claude_cmd = self._binary(settings)
        model_arg = model
        env = None  # None → subprocess inherits (native)

        if project_path is not None:
            from models import build_spawn_env, resolve_tier_model
            env_dict, _reason = build_spawn_env(settings, project_path)
            # reason set ⇒ env_dict is None ⇒ stay native with bare tier alias
            if env_dict is not None:
                env = env_dict
                if (model_arg is not None
                        and model_arg in _HEADLESS_TIER_ALIASES):
                    resolved = resolve_tier_model(
                        settings,
                        settings.effective_provider(project_path, 'claude'),
                        model_arg,
                    )
                    if resolved:
                        model_arg = resolved

        argv = [claude_cmd, '-p']
        if session_id:
            argv.extend(['--resume', session_id])
        if model_arg is not None:
            argv.extend(['--model', model_arg])
        argv.extend(['--output-format', 'json', prompt])
        if tool_policy not in (None, 'legacy'):
            extra, err = policy_argv_from_help(
                tool_policy, read_claude_help(claude_cmd))
            if err:
                raise HeadlessPolicyError(err)
            argv.extend(extra)

        plan_timeout = 30 if timeout is None else int(timeout)
        return HeadlessPlan(argv=argv, env=env, cwd=None, timeout=plan_timeout)

    def parse_headless_output(self, stdout: str) -> HeadlessResult:
        """Parse ``claude -p --output-format json`` stdout into HeadlessResult.

        Maps ``result`` → text, ``usage.input_tokens + output_tokens`` → tokens,
        ``session_id`` → session_id. Bad JSON → text=None with error note.
        """
        import json as _json
        try:
            data = _json.loads(stdout)
        except (ValueError, TypeError):
            return HeadlessResult(text=None, error='unparseable JSON')
        if not isinstance(data, dict):
            return HeadlessResult(text=None, error='unparseable JSON')
        response_text = data.get('result', '')
        usage = data.get('usage') or {}
        if not isinstance(usage, dict):
            usage = {}
        try:
            tokens = int(usage.get('input_tokens', 0) or 0) + int(
                usage.get('output_tokens', 0) or 0)
        except (TypeError, ValueError):
            tokens = 0
        sid = data.get('session_id')
        if sid is not None and sid != '':
            sid = str(sid)
        else:
            sid = None
        return HeadlessResult(
            text=response_text, tokens=tokens, session_id=sid,
            question=structured_question(data),
        )

    # --- zellij path ------------------------------------------------------

    def zellij_continue_command(self, settings, project=None):
        """The continue command string written into the per-session flag file.

        ``project`` is accepted for protocol uniformity with model-as-argv
        adapters (opencode folds the per-project model into this string); claude
        routes the model through env, so the command itself is
        project-independent. The fallback (``|| <fresh>``) is the adapter's
        declared policy (M-P3.3), not the builder's hardcode.
        """
        return build_zellij_continue_command(
            self.continue_argv(settings), self.fresh_argv(settings),
            fallback=self.caps.continue_falls_back_to_fresh,
        )

    def zellij_spawn_env(self, settings, project):
        """Env override for a NEW zellij session's server, or ``None`` (A3/M3).

        Custom-provider env can only be applied when the zellij server is first
        created (an attach inherits the server's existing env). Delegates to
        ``models.build_spawn_env``; ``spawn_zellij`` consults only this method.
        Returns ``(env_dict|None, fallback_reason|None)``.
        """
        from models import build_spawn_env
        return build_spawn_env(settings, project.path)

    # --- sessions contract ------------------------------------------------

    def list_sessions(self, project, settings=None):
        """Return the project's recent sessions as ``SessionRef``s.

        Localhost: ``HistoryReader`` (``~/.claude/history.jsonl``).
        Remote: fetch the host's history over SSH and filter by project path
        (see ``remote_sessions``). ``settings`` supplies the host profile.
        """
        try:
            from remote_sessions import host_profile_for_project, is_remote_project
            if is_remote_project(project) and settings is not None:
                prof = host_profile_for_project(settings, project)
                if prof is not None:
                    from remote_sessions import list_remote_claude_sessions
                    return list_remote_claude_sessions(prof, project)
                return []
        except Exception:
            pass
        from model import HistoryReader
        if self._history is None:
            self._history = HistoryReader()
        self._history.load()
        return [
            SessionRef(id=s.session_id, title=s.title, last_active=s.last_active)
            for s in self._history.get_sessions(project)
        ]


# ---------------------------------------------------------------------------
# OpencodeAdapter — backend #1 (P2 pilot). The seam's first non-claude consumer.
# ---------------------------------------------------------------------------

# Session-list parsing helpers (pure; fixture-tested in
# tests/test_opencode_sessions.py). They are module-level so tests can exercise
# them directly without standing up the adapter or the CLI.

_SESSIONS_CAP = 7  # parity with the claude expander


def parse_session_list_json(text, project_path, *, realpath=None, cap=_SESSIONS_CAP):
    """Parse ``opencode session list --format json`` into SessionRefs.

    The JSON form is the only route that can filter per-project: each entry
    carries a ``directory`` (the cwd the session ran in) which the table form
    omits. Entries whose ``directory`` resolves to ``project_path`` are kept,
    newest-first by ``updated`` (epoch ms, same unit as claude's last_active),
    capped at ``cap``.

    Defensive: tolerates a missing/short title, missing ``updated`` (falls back
    to ``created``/0), non-list top-level (returns []), and entries that aren't
    dicts. ``realpath`` is injectable (defaults to ``os.path.realpath``) so the
    directory comparison normalises symlinks exactly like HistoryReader.
    """
    import json as _json
    import os as _os
    if realpath is None:
        realpath = _os.path.realpath
    try:
        data = _json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    try:
        target = realpath(project_path)
    except OSError:
        target = project_path
    refs = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        directory = entry.get('directory') or entry.get('worktree') or ''
        if not directory:
            continue
        try:
            if realpath(directory) != target:
                continue
        except OSError:
            if directory != target:
                continue
        sid = entry.get('id') or entry.get('sessionID') or ''
        if not sid:
            continue
        last = entry.get('updated')
        if last is None:
            last = entry.get('created', 0)
        refs.append(SessionRef(
            id=str(sid),
            title=str(entry.get('title') or ''),
            last_active=int(last) if isinstance(last, (int, float)) else 0,
        ))
    refs.sort(key=lambda r: r.last_active, reverse=True)
    return refs[:cap]


def parse_session_list_table(text, *, cap=_SESSIONS_CAP):
    """Parse the default ``opencode session list`` TABLE output.

    Returns ``(id, title)`` tuples in display order. NOTE: the table has no
    directory column, so this CANNOT filter per-project — it exists for
    completeness/diagnostics, not for the expander. Skips the header line and
    the box-drawing separator; tolerates ragged whitespace.
    """
    out = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        # Skip the box-drawing separator row (── …).
        if set(line.strip()) <= {'─', '━', '-', ' '}:
            continue
        # Skip the header row.
        if line.lstrip().startswith('Session ID'):
            continue
        # A session row begins with the ses_ id token.
        parts = line.split(None, 1)
        if not parts or not parts[0].startswith('ses_'):
            continue
        sid = parts[0]
        rest = parts[1] if len(parts) > 1 else ''
        # The trailing "Updated" column is whitespace-separated from the title;
        # we keep the whole remainder as the title (best-effort — the table is a
        # fallback diagnostic, not the per-project source).
        out.append((sid, rest.strip()))
        if len(out) >= cap:
            break
    return out


def scan_storage_sessions(storage_dir, project_path, *, realpath=None,
                          cap=_SESSIONS_CAP):
    """Storage-scan fallback over ``~/.local/share/opencode/storage``.

    Maps ``project_path`` to a projectId via ``storage/project/*.json``'s
    ``worktree`` field, then reads ``storage/session/<projectId>/*.json``. The
    session record's timestamp is read from ``updated`` or ``time.updated``
    (layout has drifted across versions — tolerate both). Newest-first, capped.

    Returns [] on any structural surprise — this is the last-resort path and
    must never raise. ``realpath`` injectable as above.

    KNOWN GAP (opencode 1.16.2 and 1.17.0): current opencode builds
    replaced this file tree with a SQLite store (``opencode.db``), which this
    scan does NOT read — on those versions it correctly returns [] and the
    cwd-scoped CLI is the only working path. The file-layout scan is kept for
    genuinely old builds that still have the tree; SQLite support is P3
    hardening, deliberately not attempted here.
    """
    import json as _json
    import os as _os
    if realpath is None:
        realpath = _os.path.realpath
    try:
        target = realpath(project_path)
    except OSError:
        target = project_path

    project_id = None
    proj_dir = _os.path.join(storage_dir, 'project')
    try:
        proj_entries = list(_os.scandir(proj_dir))
    except (FileNotFoundError, NotADirectoryError, OSError):
        proj_entries = []
    for entry in proj_entries:
        if not entry.name.endswith('.json'):
            continue
        try:
            with open(entry.path) as f:
                meta = _json.load(f)
        except (OSError, ValueError):
            continue
        worktree = meta.get('worktree') or meta.get('directory') or ''
        if not worktree:
            continue
        try:
            same = realpath(worktree) == target
        except OSError:
            same = worktree == target
        if same:
            project_id = meta.get('id') or entry.name[:-len('.json')]
            break
    if not project_id:
        return []

    sess_dir = _os.path.join(storage_dir, 'session', project_id)
    refs = []
    try:
        sess_entries = list(_os.scandir(sess_dir))
    except (FileNotFoundError, NotADirectoryError, OSError):
        return []
    for entry in sess_entries:
        if not entry.name.endswith('.json'):
            continue
        try:
            with open(entry.path) as f:
                rec = _json.load(f)
        except (OSError, ValueError):
            continue
        sid = rec.get('id') or entry.name[:-len('.json')]
        last = rec.get('updated')
        if last is None:
            t = rec.get('time')
            if isinstance(t, dict):
                last = t.get('updated', t.get('created', 0))
            else:
                last = rec.get('created', 0)
        refs.append(SessionRef(
            id=str(sid),
            title=str(rec.get('title') or ''),
            last_active=int(last) if isinstance(last, (int, float)) else 0,
        ))
    refs.sort(key=lambda r: r.last_active, reverse=True)
    return refs[:cap]


class OpencodeAdapter:
    """opencode adapter — the P2 pilot, full capabilities, natively
    multi-provider.

    Spawn modes:
      * ``fresh``    — ``opencode``
      * ``continue`` — ``opencode -c`` with the trap/fallback wrapper
      * ``resume``   — ``opencode -s <id>``

    Model: per-project model string is passed verbatim as ``-m <value>`` when
    set (e.g. ``ollama/qwen3.5:cloud`` — opencode's native provider/model form,
    aligned with the VM's opencode.json provider). NO env injection, NO ccr —
    opencode reaches providers itself. Empty/default → no ``-m`` (opencode uses
    its own configured default).

    Sessions: ``opencode session list --format json`` filtered by directory
    (primary), storage-scan fallback. See the parser helpers above.
    """
    id = 'opencode'
    display_name = 'OpenCode'
    # M-UX.10 (C7): recovery hint surfaced on a missing-binary spawn failure.
    install_hint = 'Install from opencode.ai'
    install_command = 'curl -fsSL https://opencode.ai/install | bash'
    caps = HarnessCaps(
        continue_=True,
        resume_by_id=True,
        sessions=True,
        rich_status=True,
        model_select=True,
        headless_json=True,
        # W5 probe 2026-08-05 (opencode 1.3.17 on the primary workstation):
        # ``opencode run <prompt> --format json`` one-shot NDJSON works via
        # ollama pool; resume via ``-s <sessionID>`` keeps the same session
        # headlessly. headless_chat=True.
        headless_chat=True,
    )

    def __init__(self, *, run_fn=None, storage_dir=None):
        # ``run_fn`` runs the session-list CLI; injectable so tests never shell
        # out. It takes (argv:list, cwd:str|None) and returns (rc:int,
        # stdout:str) or None on failure — cwd is part of the contract because
        # `opencode session list` is cwd-scoped.
        # ``storage_dir`` overrides the storage-scan root for tests.
        self._run_fn = run_fn
        self._storage_dir = storage_dir

    # --- binary -----------------------------------------------------------

    def _binary(self, settings):
        """``agents['opencode']['binary']`` if set, else ``opencode``."""
        cfg = settings.harnesses.get('opencode') if isinstance(settings.harnesses, dict) else None
        if isinstance(cfg, dict):
            b = (cfg.get('binary') or '').strip()
            if b:
                return b
        return 'opencode'

    def _model_args(self, settings, project):
        """``['-m', value]`` for a set per-project model, else ``[]``."""
        model = settings.effective_model(project.path)
        if model and self.caps.model_select:
            return ['-m', model]
        return []

    # --- spawn contract ---------------------------------------------------

    def fresh_argv(self, settings, project):
        return [self._binary(settings)] + self._model_args(settings, project)

    def continue_argv(self, settings, project):
        # ``-m <model>`` before ``-c`` per the spec's example form
        # (``opencode -m <model> -c``); flag order is otherwise immaterial.
        return ([self._binary(settings)] + self._model_args(settings, project)
                + ['-c'])

    def resume_argv(self, settings, project, session_id):
        return ([self._binary(settings)] + self._model_args(settings, project)
                + ['-s', session_id])

    def spawn_plan(self, settings, project, mode, session_id=None):
        """Uniform spawn contract (A4). opencode needs no env override — it is
        natively multi-provider — so env is always None and there is no ccr
        fallback to surface.

        For ``continue`` the model flag must fold INTO the fallback wrapper so
        BOTH the ``opencode -c`` attempt and the bare-``opencode`` fallback
        carry ``-m <model>`` (review n3 / A3): the flag-file content is
        ``opencode -m <model> -c || opencode -m <model>``.
        """
        if mode == 'resume':
            if not session_id:
                raise ValueError("resume mode requires a session_id")
            argv = self.resume_argv(settings, project, session_id)
        elif mode == 'fresh':
            argv = self.fresh_argv(settings, project)
        elif mode == 'continue':
            argv = build_continue_wrapper(
                self.continue_argv(settings, project),
                self.fresh_argv(settings, project),
                fallback=self.caps.continue_falls_back_to_fresh,
            )
        else:
            raise ValueError(f"unknown spawn mode: {mode!r}")
        return SpawnPlan(argv=argv, env=None, fallback_reason=None)

    # --- headless contract (PAA scans + chat_turn) -------------------------

    def headless_plan(self, prompt, settings, project_path, *,
                      session_id=None, model=None,
                      tool_policy='legacy', timeout=None):
        """One-shot / resume via ``opencode run`` (probed on the primary workstation 2026-08-05).

        Argv (verified against ``opencode run --help`` + live ollama one-shot)::

            [bin, 'run', prompt, '--format', 'json']  # + optional -m / -s

        Resume: ``-s <sessionID>`` keeps the same session (headless_chat).
        Model: explicit *model*, else ``settings.effective_model(project_path)``
        (interactive axis — not claude tier aliases). Env always None.

        No verified read-only flag. A non-legacy ``tool_policy`` returns None
        so the caller can refuse instead of guessing argv.
        """
        if tool_policy not in (None, 'legacy'):
            return None
        binary = self._binary(settings)
        argv = [binary, 'run', prompt, '--format', 'json']
        argv.extend(_headless_model_flag(
            settings, project_path, model,
            model_select=self.caps.model_select,
        ))
        if session_id:
            argv.extend(['-s', session_id])
        plan_timeout = 30 if timeout is None else int(timeout)
        return HeadlessPlan(argv=argv, env=None, cwd=None, timeout=plan_timeout)

    def parse_headless_output(self, stdout: str) -> HeadlessResult:
        """Parse ``opencode run --format json`` NDJSON event stream.

        Events observed live: ``step_start`` / ``text`` / ``step_finish``.
        Text is concatenated from ``type=="text"`` → ``part.text``; tokens
        summed from ``step_finish.part.tokens.input+output``; session from
        any event's ``sessionID``.

        Failure: ``type=="error"`` (or equivalent) must not be papered over by
        empty success text + sessionID — see error-event handling below.
        """
        import json as _json
        texts = []
        sid = None
        tokens = 0
        saw_json = False
        errors = []
        for line in (stdout or '').splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = _json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            saw_json = True
            if obj.get('sessionID'):
                sid = str(obj['sessionID'])
            etype = obj.get('type')
            part = obj.get('part')
            if not isinstance(part, dict):
                part = {}
            if etype == 'error':
                # Extract a human-readable note from common shapes.
                err = obj.get('error')
                msg = None
                if isinstance(err, str) and err.strip():
                    msg = err.strip()
                elif isinstance(err, dict):
                    for key in ('message', 'name', 'data'):
                        v = err.get(key)
                        if isinstance(v, str) and v.strip():
                            msg = v.strip()
                            break
                        if v is not None and not isinstance(v, (dict, list)):
                            msg = str(v)
                            break
                if msg is None:
                    m = obj.get('message')
                    if isinstance(m, str) and m.strip():
                        msg = m.strip()
                if msg is None:
                    pmsg = part.get('message') or part.get('text')
                    if isinstance(pmsg, str) and pmsg.strip():
                        msg = pmsg.strip()
                errors.append(msg or 'opencode error event')
            elif etype == 'text':
                t = part.get('text')
                if t is not None and t != '':
                    texts.append(str(t))
            elif etype == 'step_finish':
                tok = part.get('tokens') or {}
                if isinstance(tok, dict):
                    try:
                        tokens += int(tok.get('input', 0) or 0) + int(
                            tok.get('output', 0) or 0)
                    except (TypeError, ValueError):
                        pass
        if not saw_json:
            return HeadlessResult(text=None, error='unparseable JSON')
        joined = ''.join(texts)
        # Safer default: any error event → fail with text=None (even when
        # sessionID present and/or partial text was emitted). Empty success
        # text must not paper over tool/model error events.
        if errors:
            err_note = errors[-1] if len(errors) == 1 else '; '.join(errors)
            return HeadlessResult(
                text=None, tokens=tokens, session_id=sid, error=err_note)
        return HeadlessResult(
            text=joined, tokens=tokens, session_id=sid)

    # --- zellij path ------------------------------------------------------

    def zellij_continue_command(self, settings, project=None):
        """Flag-file content. The model folds into BOTH halves so the create
        pane's continue-or-fresh both target the chosen provider/model:
        ``opencode -m <model> -c || opencode -m <model>``. The fallback is the
        adapter's declared policy (M-P3.3), not the builder's hardcode.
        """
        fallback = self.caps.continue_falls_back_to_fresh
        if project is None:
            # Defensive: a model-less command if no project context (shouldn't
            # happen via terminal.py, which always passes the project).
            return build_zellij_continue_command(
                [self._binary(settings), '-c'], [self._binary(settings)],
                fallback=fallback)
        return build_zellij_continue_command(
            self.continue_argv(settings, project),
            self.fresh_argv(settings, project),
            fallback=fallback,
        )

    def zellij_spawn_env(self, settings, project):
        """No env override for opencode (A3) — natively multi-provider, no ccr.
        Returns ``(None, None)`` so terminal.py inherits os.environ unchanged.
        """
        return (None, None)

    # --- sessions contract ------------------------------------------------

    def _run(self, argv, cwd=None):
        """Run a session-list command in ``cwd`` → (rc, stdout) or None.

        ``cwd`` is part of the run contract, not an afterthought: the P2 VM
        gate found ``opencode session list`` is CWD-SCOPED — invoked from the
        wrong directory it reports another project's (or zero) sessions even
        though the JSON carries per-entry directories. Injectable ``run_fn``
        takes ``(argv, cwd)`` for the same reason. A bad/missing cwd makes
        subprocess.run raise (caught → None → storage fallback). Never raises.
        """
        if self._run_fn is not None:
            return self._run_fn(argv, cwd)
        import subprocess
        try:
            r = subprocess.run(argv, capture_output=True, text=True,
                               timeout=10, stdin=subprocess.DEVNULL, cwd=cwd)
            return (r.returncode, r.stdout)
        except (OSError, subprocess.SubprocessError):
            return None

    def list_sessions(self, project, settings=None):
        """Recent sessions for ``project`` as SessionRefs (cap 7, newest-first).

        Primary: ``opencode session list --format json -n N`` run **from the
        project directory** (the CLI is cwd-scoped; running
        it from PM's own cwd returned 0 rows while the same command from the
        project dir returned the real sessions) and then filtered by each
        entry's ``directory``. Remote projects run the same CLI over SSH in
        ``project.remote_cwd``. Fallback: storage scan over the OLD file layout
        (``storage/project`` + ``storage/session``), localhost only — KNOWN GAP:
        current opencode builds (1.16+/1.17) store sessions in SQLite
        (``opencode.db``). Defensive throughout — total failure returns [].
        """
        binary = self._binary(settings) if settings is not None else 'opencode'
        try:
            from remote_sessions import (
                host_profile_for_project, is_remote_project, list_remote_cli_sessions,
            )
            if is_remote_project(project) and settings is not None:
                prof = host_profile_for_project(settings, project)
                if prof is None:
                    return []
                from remote_sessions import parse_opencode_sessions_remote
                return list_remote_cli_sessions(
                    prof, project,
                    [binary, 'session', 'list', '--format', 'json', '-n', '200'],
                    lambda out: parse_opencode_sessions_remote(out, project),
                )
        except Exception:
            pass
        # Ask for a few extra rows before the per-directory filter trims to cap.
        result = self._run([binary, 'session', 'list', '--format', 'json',
                            '-n', '200'], cwd=project.path)
        if result is not None:
            rc, out = result
            if rc == 0 and out and out.strip():
                refs = parse_session_list_json(out, project.path)
                # Even rc==0 with valid-but-empty JSON is a legitimate "no
                # sessions" answer; only fall through when JSON parsing yielded
                # nothing AND the output wasn't valid JSON list. parse returns []
                # for both, so prefer the storage scan only when the CLI failed.
                if refs:
                    return refs
        # Fallback: storage scan (old file layout only — see docstring).
        import os as _os
        storage = self._storage_dir or _os.path.expanduser(
            '~/.local/share/opencode/storage')
        return scan_storage_sessions(storage, project.path)


# ---------------------------------------------------------------------------
# GrokAdapter — backend #2 (P3). xAI "Grok Build" (binary ``grok``).
# ---------------------------------------------------------------------------

# Session-list parser for ``grok sessions list`` (pure; fixture-tested in
# tests/test_grok_sessions.py). Module-level so tests exercise it directly.

def parse_grok_session_list(text, *, cap=_SESSIONS_CAP):
    """Parse ``grok sessions list`` fixed-column text into SessionRefs.

    Grok ships a real, auth-free, cwd-scoped ``grok sessions list`` subcommand
    with no ``--json`` flag, so we parse the fixed columns. Observed shape is a
    header row then one row per session::

        SESSION ID                            CREATED     UPDATED     STATUS      SUMMARY
        019eb297-fa74-7741-863e-d8aa822ac7bf  2026-06-10  2026-06-10  local  Reply with exactly: hook-test-ok

    Columns are whitespace-separated and the SUMMARY is free text that may
    itself contain spaces, so we split off the four fixed leading tokens
    (id, created, updated, status) and keep the remainder as the title. The
    SESSION ID is the UUIDv7 (``SessionRef.id`` = it, verbatim — resume uses it).

    The CLI emits rows newest-first by UPDATED. UPDATED is DATE-ONLY
    granularity, so within a single day the date can't break ties — but a
    UUIDv7 id is millisecond time-ordered, so we preserve the CLI's order and
    DO NOT re-sort by the coarse date (a date-key sort would scramble same-day
    rows). ``last_active`` is the UPDATED date parsed to an epoch (00:00 UTC)
    for the expander's display only; ordering rides the CLI's newest-first
    emission, capped at ``cap`` (parity with the other expanders).

    Defensive: the header is skipped (its first token is ``SESSION``, never a
    UUID); blank lines and any row whose first token isn't a UUID-shaped
    36-char hyphenated id are ignored; a row missing the trailing columns
    yields an empty title rather than raising. Never raises.
    """
    import re as _re
    import calendar as _calendar
    import time as _time
    _uuid_re = _re.compile(
        r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
        r'[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')

    def _date_to_epoch(s):
        try:
            return _calendar.timegm(_time.strptime(s, '%Y-%m-%d'))
        except (ValueError, TypeError):
            return 0

    refs = []
    for raw in (text or '').splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        # Split into the four fixed leading tokens + free-text remainder.
        parts = line.split(None, 4)
        if not parts:
            continue
        sid = parts[0]
        if not _uuid_re.match(sid):
            # Header row ("SESSION ID …") and any non-session noise.
            continue
        updated = parts[2] if len(parts) > 2 else ''
        title = parts[4].strip() if len(parts) > 4 else ''
        refs.append(SessionRef(
            id=sid,
            title=title,
            last_active=_date_to_epoch(updated),
        ))
        if len(refs) >= cap:
            break
    return refs


# Grok 1.0.70 ``-c`` sorts by ``summary.json`` ``last_active_at``. One process
# can load an older session and then start a new one in-process. On shutdown
# it finalizes every session it loaded, and the previously loaded session is
# written last, so its stamp is newer than the conversation on screen. The
# next ``grok -c`` reopens the old session, and that open stamps it again.
# ``prompt_history.jsonl`` is appended only when the user sends a prompt, so
# its last ``session_id`` is the conversation to resume. Do not sort by
# ``grok sessions list`` or ``last_active_at`` — both follow the bad stamp.
_GROK_SESSION_ID_RE = re.compile(
    r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
    r'[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
# Bound the read. A prompt history of a few MB is normal; an 8MB tail still
# holds the last record unless one prompt itself exceeds the cap.
_PROMPT_HISTORY_READ_MAX = 8 * 1024 * 1024


def native_grok_home():
    """Native Grok home (``~/.grok``). Tests replace this.

    Custom-provider spawns set ``GROK_HOME`` to a managed sessionless home.
    This function is only for the native continue lookup and must not follow
    that env var.
    """
    return os.path.expanduser('~/.grok')


def grok_cwd_session_dir(cwd, grok_home=None):
    """Directory Grok uses for one working directory's sessions.

    Layout: ``<home>/sessions/<percent-encoded absolute cwd>/``.
    """
    import urllib.parse
    home = native_grok_home() if grok_home is None else grok_home
    encoded = urllib.parse.quote(os.path.abspath(cwd), safe='')
    return os.path.join(home, 'sessions', encoded)


def last_prompt_history_session_id(history_path):
    """Last UUID ``session_id`` in ``prompt_history.jsonl``, or None.

    Incomplete trailing lines (a concurrent append) are skipped. Never raises.
    """
    import json as _json
    try:
        with open(history_path, 'rb') as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = 0
            if size > _PROMPT_HISTORY_READ_MAX:
                start = size - _PROMPT_HISTORY_READ_MAX
            fh.seek(start)
            data = fh.read()
    except OSError:
        return None
    if start and data:
        newline = data.find(b'\n')
        if newline == -1:
            return None
        data = data[newline + 1:]
    last = None
    for raw in data.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = _json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        sid = obj.get('session_id')
        if isinstance(sid, str) and _GROK_SESSION_ID_RE.match(sid):
            last = sid
    return last


def resolve_native_grok_continue(cwd, *, grok_home=None):
    """How a local native continue should start.

    Returns ``('resume', session_id)``, ``('fresh', None)``, or
    ``('continue', None)``.

    ``continue`` keeps today's ``grok -c`` (no prompt history). ``fresh``
    is a history id whose session directory is gone: do not fall through to
    ``grok -c``, which can prefer an older shutdown-stamped session.
    ``resume`` is ``grok -r <id>`` for the last prompt's session.
    """
    if not cwd:
        return ('continue', None)
    base = grok_cwd_session_dir(cwd, grok_home)
    sid = last_prompt_history_session_id(
        os.path.join(base, 'prompt_history.jsonl'))
    if not sid:
        return ('continue', None)
    if os.path.isdir(os.path.join(base, sid)):
        return ('resume', sid)
    return ('fresh', None)


def _grok_continue_uses_native_home(settings, project_path):
    """True when this spawn uses ``~/.grok``, not a managed ``GROK_HOME``.

    Same split as ``models.build_grok_spawn_env`` — literally: both ask
    ``models.grok_usable_provider``, so no provider, or an unusable one
    (no base_url, or no models), falls back to native. A usable custom
    provider is sessionless and must stay on ``grok -c``.
    """
    from models import grok_usable_provider
    _pid, prov, _reason = grok_usable_provider(settings, project_path)
    return prov is None


class GrokAdapter:
    """xAI "Grok Build" adapter — backend #2 (P3), full capabilities.

    Spawn modes:
      * ``fresh``    — ``grok``
      * ``continue`` — local native: ``grok -r <id>`` for the last
        ``prompt_history.jsonl`` session when that session directory exists,
        falling back to a fresh ``grok`` (not ``grok -c``). No history keeps
        ``grok -c`` with the trap/fallback wrapper. The probe (probe.md Q1)
        observed ``grok -c`` exits 1 with "No session found for current
        directory" when there's nothing to continue — clean, claude-like —
        so ``caps.continue_falls_back_to_fresh=True``. Custom-provider and
        remote continues stay on ``grok -c`` (the managed home is sessionless;
        remote history is on the other host, and the SSH argv rebuild turns
        every bash continue wrapper back into ``-c``).
      * ``resume``   — ``grok -r <id>`` (F2: ids are UUIDv7 from
        ``grok sessions list``; local-id resume is auth-free per the probe).

    Model: per-project model string passed verbatim as ``-m <value>`` when set
    + ``caps.model_select``. Native grok reaches custom OpenAI-compatible
    endpoints (the ollama pool) via its OWN ``~/.grok/config.toml``
    ``[model.<key>]`` — the model id there is a grok config KEY (e.g.
    ``pool-qwen``), and PM injects NO env. A custom Settings → Models provider
    (2026-10-05) is different: PM injects ``GROK_MODELS_BASE_URL`` +
    ``XAI_API_KEY`` + a managed sessionless ``GROK_HOME`` (per-provider home
    under the PM dotdir whose config wires every catalog model as BYOK —
    never writes ``~/.grok/``) and the model is ALWAYS explicit via
    :func:`models.resolve_grok_model` (a bare endpoint would otherwise pick
    its first listed model, which may not support chat). Empty/default →
    no ``-m``.

    NO ``--no-auto-update`` injection (F5: user's tool, user's policy — the
    bench pins versions bench-side via ``[cli] auto_update = false``). NO
    ``--no-alt-screen`` injection (F7: alt-screen is fine in VTE, claude/opencode
    precedent; reserved as a documented fallback only).

    LEADER DAEMON (F6): grok runs a persistent client/leader architecture
    (``~/.grok/leader.sock``). PM's pane child is a CLIENT; the leader is
    grok-owned and survives a client SIGTERM (analogous to the zellij server).
    PM does NO lifecycle management of the leader — group-kill
    (emergency_shutdown / _kill_child) takes the client only, by design.
    """
    id = 'grok'
    display_name = 'Grok Build'
    # Gate argv belt-and-suspenders (probe-verified 2026-10-01):
    # run_terminal_cmd is the REAL internal shell-tool id (the
    # run_terminal_command spelling is silently ignored by this binary);
    # write/search_replace are the file-write ids from the model's own
    # tool list. --disallowed-tools REMOVES the tools; the --deny rules
    # remain the first layer.
    GATE_DISALLOWED_TOOLS = 'run_terminal_cmd,write,search_replace'
    # M-UX.10 (C7): recovery hint surfaced on a missing-binary spawn failure —
    # the curl one-liner from the README's "Installing Grok Build".
    install_hint = 'Install: curl -fsSL https://x.ai/cli/install.sh | bash'
    install_command = 'curl -fsSL https://x.ai/cli/install.sh | bash'
    # Local argv in front of ssh for interactive remote sessions. ``grok wrap``
    # forwards OSC 52 to this computer's clipboard. VTE does not. Override or
    # clear it with harnesses['grok']['remote_spawn'] (Settings → Harnesses).
    remote_spawn_prefix = ('grok', 'wrap')
    caps = HarnessCaps(
        continue_=True,
        resume_by_id=True,
        sessions=True,
        rich_status=True,
        model_select=True,
        headless_json=True,
        # W5 probe 2026-08-05 (grok 0.2.118 on the primary workstation):
        # ``grok -p <prompt> --output-format json`` one-shot works; resume via
        # ``-r <sessionId>`` keeps the same session headlessly. headless_chat=True.
        # Live cost ~$0.026 xAI (no ollama model key configured on this host).
        headless_chat=True,
        # F1: `grok -c` exits 1 cleanly on nothing-to-continue (probe Q1), so
        # the standard `-c || fresh` fallback applies — same as claude/opencode.
        continue_falls_back_to_fresh=True,
    )

    def __init__(self, *, run_fn=None):
        # ``run_fn(argv, cwd) -> (rc, stdout) | None`` runs the session-list CLI;
        # injectable so tests never shell out. cwd is part of the contract:
        # ``grok sessions list`` is cwd-scoped (probe Q4 — run it from the target
        # project dir), exactly like opencode's.
        self._run_fn = run_fn

    # --- binary -----------------------------------------------------------

    def _binary(self, settings):
        """``agents['grok']['binary']`` if set, else ``grok``."""
        cfg = settings.harnesses.get('grok') if isinstance(settings.harnesses, dict) else None
        if isinstance(cfg, dict):
            b = (cfg.get('binary') or '').strip()
            if b:
                return b
        return 'grok'

    def _model_args(self, settings, project):
        """``['-m', value]`` for a resolved model, else ``[]``.

        Native: the per-project pin verbatim (historical behavior). Custom
        Settings provider: :func:`models.resolve_grok_model` — always a
        concrete ``-m`` so grok never falls through to the endpoint's first
        listed model (probe 2026-10-05: that model may not support chat).
        """
        from models import resolve_grok_model
        model = resolve_grok_model(settings, project.path)
        if model and self.caps.model_select:
            return ['-m', model]
        return []

    # --- spawn contract ---------------------------------------------------

    def fresh_argv(self, settings, project):
        return [self._binary(settings)] + self._model_args(settings, project)

    def continue_argv(self, settings, project):
        return ([self._binary(settings)] + self._model_args(settings, project)
                + ['-c'])

    def resume_argv(self, settings, project, session_id):
        return ([self._binary(settings)] + self._model_args(settings, project)
                + ['-r', session_id])

    def _continue_choice(self, settings, project):
        """``resolve_native_grok_continue`` for a local native project.

        Remote projects and usable custom providers stay on ``('continue',
        None)`` so the spawn remains ``grok -c``.
        """
        if project is None:
            return ('continue', None)
        try:
            from remote_sessions import is_remote_project
            if is_remote_project(project):
                return ('continue', None)
        except Exception:
            return ('continue', None)
        path = getattr(project, 'path', None) or ''
        if not path or not _grok_continue_uses_native_home(settings, path):
            return ('continue', None)
        return resolve_native_grok_continue(path)

    def _continue_spawn_argv(self, settings, project):
        """Argv for continue mode: ``-r`` wrapper, fresh, or ``-c`` wrapper."""
        fresh = self.fresh_argv(settings, project)
        kind, sid = self._continue_choice(settings, project)
        if kind == 'fresh':
            return fresh
        if kind == 'resume':
            cont = self.resume_argv(settings, project, sid)
        else:
            cont = self.continue_argv(settings, project)
        return build_continue_wrapper(
            cont, fresh, fallback=self.caps.continue_falls_back_to_fresh,
        )

    def spawn_plan(self, settings, project, mode, session_id=None):
        """Uniform spawn contract (A4). Env delegates to
        ``models.build_grok_spawn_env``: custom Settings provider → derived
        ``GROK_MODELS_BASE_URL``/``XAI_API_KEY`` + managed sessionless
        ``GROK_HOME``; native → ``None`` (grok's own creds). A
        requested-but-unusable provider degrades to native with
        ``fallback_reason`` (same toast shape as claude).

        For ``continue`` the model flag folds INTO the fallback wrapper so BOTH
        halves carry ``-m <model>``. Local native continue resumes the last
        prompt-history session (``grok -m <model> -r <id> || grok -m <model>``)
        when that session directory exists. With no history the flag-file
        content stays ``grok -m <model> -c || grok -m <model>``.
        """
        if mode == 'resume':
            if not session_id:
                raise ValueError("resume mode requires a session_id")
            argv = self.resume_argv(settings, project, session_id)
        elif mode == 'fresh':
            argv = self.fresh_argv(settings, project)
        elif mode == 'continue':
            argv = self._continue_spawn_argv(settings, project)
        else:
            raise ValueError(f"unknown spawn mode: {mode!r}")
        from models import build_grok_spawn_env
        env, reason = build_grok_spawn_env(
            settings, project.path, session_id=session_id)
        return SpawnPlan(argv=argv, env=env, fallback_reason=reason)

    # --- headless contract (PAA scans + chat_turn) -------------------------

    def headless_plan(self, prompt, settings, project_path, *,
                      session_id=None, model=None,
                      tool_policy='legacy', timeout=None,
                      approval_sock=None, approval_token=None,
                      reasoning_effort=None):
        """One-shot / resume via ``grok -p`` (probed on the primary workstation 2026-08-05).

        Argv (verified against ``grok --help`` + live one-shot)::

            [bin, '-p', prompt, '--output-format', 'json']  # + -m / -r

        Resume: ``-r <sessionId>`` reuses the session (headless_chat).
        Model: explicit *model* wins; else ``models.resolve_grok_model`` for
        a non-empty *project_path* (native pin verbatim, custom provider →
        concrete provider model), else the legacy
        ``settings.effective_model(project_path)`` read. Env: the compat-MCP
        isolation pair below is ALWAYS present; a custom Settings provider for
        a non-empty *project_path* adds ``GROK_MODELS_BASE_URL``/``XAI_API_KEY``
        + a managed sessionless ``GROK_HOME``
        (``models.build_grok_spawn_env``). ``project_path == ''`` (PAA
        Telegram turns) is byte-identical to the historical native posture —
        NO provider env, NO provider-driven ``-m`` (PAA SAFETY INVARIANT:
        their headless stays native-only pending recertification).

        ``tool_policy='plan'`` is belt-and-suspenders: it keeps the compat alias
        ``--permission-mode plan`` AND appends deny rules that grok documents
        as always enforced (they win over every permission mode, even
        bypassPermissions / always-approve): ``--deny Edit --deny Write
        --deny Bash --deny MCPTool``. Live probes on 2026-09-30 showed both
        ``--permission-mode plan`` and ``dontAsk`` still allowed /tmp file
        creation, so the flags alone are not read-only.
        ``tool_policy='armed'`` adds ``--permission-mode acceptEdits``.
        Legacy (the scan default) adds neither, and never adds
        ``--always-approve``, ``bypassPermissions``, or ``dontAsk``.

        ``tool_policy='gate'`` (rw PAA Telegram bot turns only) adds
        ``--permission-mode bypassPermissions`` plus deny rules for the
        built-in mutators — ``--deny Edit --deny Write --deny Bash`` —
        and EXPLICITLY no ``--deny MCPTool``: the bot-owned MCP server
        (``paa_mcp.py``, registered as ``paa-shell`` in the PAA cwd's
        ``.grok/config.toml``) is the mutation channel, and every
        ``run_command`` call is vetted by the approval broker's automated
        reviewer (verdict-final, the maintainer 2026-10-01). This is the maintainer's
        explicit 2026-09-30 override of the repo-wide
        ``bypassPermissions`` ban, and it exists ONLY here. It is safe
        because grok does NOT fire PreToolUse hooks in headless ``-p``
        mode (probe-proven 2026-10-01, which is what killed the old
        hook-based gate): enforcement is the built-in deny rules plus
        broker-gated MCP-only mutations — there is no ungated path. The
        env half injects ``PAA_APPROVAL_SOCK``/``PAA_APPROVAL_TOKEN``
        (the broker channel the MCP server passes through to its own
        process; without both halves the server lists zero tools). A gate
        request missing either half raises :class:`HeadlessPolicyError` —
        never build a gate argv with half a review channel. plan/armed/
        legacy keep every guarantee above and never emit
        bypassPermissions.

        The gate argv also carries ``--disallowed-tools
        run_terminal_cmd,write,search_replace`` (belt-and-suspenders under
        the deny rules): live probe 2026-10-01 proved
        ``run_terminal_cmd`` is the real internal shell-tool id (the
        ``run_terminal_command`` spelling is silently ignored), and
        ``write``/``search_replace`` are the file-write ids from the
        model's own tool list. ``--disallowed-tools`` REMOVES the tools;
        the deny rules stay as the first layer.

        *reasoning_effort* (item 4, 2026-10-01) appends
        ``--reasoning-effort <value>`` for ANY policy when set to
        anything but 'none' — the gate reviewer runs with
        ``reviewer_effort`` from paa-telegram.json (default 'low') and
        the user's turns with ``chat_effort`` (default 'medium').
        """
        binary = self._binary(settings)
        argv = [binary]
        if session_id:
            argv.extend(['-r', session_id])
        path = project_path or ''
        provider_env = None
        if path:
            # Non-empty path only: '' is the PAA native-only invariant.
            from models import build_grok_spawn_env, resolve_grok_model
            provider_env, _reason = build_grok_spawn_env(
                settings, path, session_id=session_id)
            if model is None:
                try:
                    model = resolve_grok_model(settings, path)
                except Exception:
                    model = None
        argv.extend(_headless_model_flag(
            settings, project_path, model,
            model_select=self.caps.model_select,
        ))
        argv.extend(['-p', prompt, '--output-format', 'json'])
        if tool_policy == 'plan':
            argv.extend(['--permission-mode', 'plan'])
            argv.extend(['--deny', 'Edit', '--deny', 'Write',
                         '--deny', 'Bash', '--deny', 'MCPTool'])
        elif tool_policy == 'armed':
            argv.extend(['--permission-mode', 'acceptEdits'])
        elif tool_policy == 'gate':
            if not approval_sock or not approval_token:
                raise HeadlessPolicyError(
                    "tool_policy 'gate' requires both halves of the "
                    'approval review channel (approval_sock, approval_token)')
            argv.extend(['--permission-mode', 'bypassPermissions'])
            argv.extend(['--deny', 'Edit', '--deny', 'Write', '--deny', 'Bash'])
            argv.extend(['--disallowed-tools',
                         self.GATE_DISALLOWED_TOOLS])
        elif tool_policy not in (None, 'legacy'):
            raise HeadlessPolicyError(f'unknown tool_policy {tool_policy!r}')
        if reasoning_effort and str(reasoning_effort) != 'none':
            argv.extend(['--reasoning-effort', str(reasoning_effort)])
        plan_timeout = 30 if timeout is None else int(timeout)
        # Compat MCP isolation (2026-10-01, PAA self-review): grok's
        # claude/cursor compat layers import every MCP server the maintainer has
        # configured (~/.claude.json: linux-use, supabase, cc-vision) into
        # every headless run, and under bypassPermissions those tools run
        # with no permission check and no review. PAA turns must see only
        # the project-scoped paa-shell server. Probe-verified on this
        # binary: the env switches mark the imported servers [disabled].
        # The pair is merged into whatever base env won (provider env for a
        # custom provider, os.environ otherwise) — never dropped.
        env = dict(provider_env) if provider_env is not None else {**os.environ}
        env['GROK_CLAUDE_MCPS_ENABLED'] = '0'
        env['GROK_CURSOR_MCPS_ENABLED'] = '0'
        if tool_policy == 'gate':
            env['PAA_APPROVAL_SOCK'] = str(approval_sock)
            env['PAA_APPROVAL_TOKEN'] = str(approval_token)
        return HeadlessPlan(argv=argv, env=env, cwd=None,
                            timeout=plan_timeout)

    def parse_headless_output(self, stdout: str) -> HeadlessResult:
        """Parse ``grok -p --output-format json`` single-object stdout.

        Live shape: ``text``, ``sessionId``, ``usage.input_tokens`` +
        ``usage.output_tokens``.
        """
        import json as _json
        try:
            data = _json.loads(stdout)
        except (ValueError, TypeError):
            return HeadlessResult(text=None, error='unparseable JSON')
        if not isinstance(data, dict):
            return HeadlessResult(text=None, error='unparseable JSON')
        text = data.get('text')
        if text is not None:
            text = str(text)
        else:
            text = ''
        usage = data.get('usage') or {}
        if not isinstance(usage, dict):
            usage = {}
        try:
            tokens = int(usage.get('input_tokens', 0) or 0) + int(
                usage.get('output_tokens', 0) or 0)
        except (TypeError, ValueError):
            tokens = 0
        sid = data.get('sessionId')
        if sid is not None and sid != '':
            sid = str(sid)
        else:
            sid = None
        return HeadlessResult(
            text=text, tokens=tokens, session_id=sid,
            question=structured_question(data),
        )

    # --- zellij path ------------------------------------------------------

    def zellij_continue_command(self, settings, project=None):
        """Flag-file content. The model folds into BOTH halves (like opencode)
        so the create pane's continue-or-fresh both target the chosen grok
        model key. Local native continue with a prompt-history session is
        ``grok -m <model> -r <id> || grok -m <model>``. Otherwise
        ``grok -m <model> -c || grok -m <model>``. The fallback is the
        adapter's declared policy (M-P3.3), not the builder's hardcode.
        The id is resolved when the zellij session is created. A later
        in-process ``session/new`` is picked up the next time that command
        is written.
        """
        fallback = self.caps.continue_falls_back_to_fresh
        if project is None:
            return build_zellij_continue_command(
                [self._binary(settings), '-c'], [self._binary(settings)],
                fallback=fallback)
        fresh = self.fresh_argv(settings, project)
        kind, sid = self._continue_choice(settings, project)
        if kind == 'fresh':
            return shlex.join(fresh)
        if kind == 'resume':
            cont = self.resume_argv(settings, project, sid)
        else:
            cont = self.continue_argv(settings, project)
        return build_zellij_continue_command(cont, fresh, fallback=fallback)

    def zellij_spawn_env(self, settings, project):
        """Env override for a NEW zellij session's server, or ``(None, None)`` (A3/M3).

        Delegates to ``models.build_grok_spawn_env``: custom Settings provider
        → the derived ``GROK_MODELS_BASE_URL``/``XAI_API_KEY`` + managed
        sessionless ``GROK_HOME``; native → ``(None, None)`` so terminal.py
        inherits os.environ unchanged (grok reaches native pool models through
        its own ``~/.grok/config.toml``). The model folds into the flag-file
        command via ``_model_args`` / ``zellij_continue_command``. Returns
        ``(env_dict|None, fallback_reason|None)``.
        """
        from models import build_grok_spawn_env
        return build_grok_spawn_env(settings, project.path)

    # --- sessions contract ------------------------------------------------

    def _run(self, argv, cwd=None):
        """Run ``grok sessions list`` in ``cwd`` → (rc, stdout) or None.

        ``cwd`` is part of the run contract: ``grok sessions list`` is
        CWD-SCOPED (probe Q4 — it lists the invoking directory's sessions), the
        same constraint opencode's lister carries. Injectable ``run_fn`` takes
        ``(argv, cwd)``. Never raises (any subprocess error → None → []).
        """
        if self._run_fn is not None:
            return self._run_fn(argv, cwd)
        import subprocess
        try:
            r = subprocess.run(argv, capture_output=True, text=True,
                               timeout=10, stdin=subprocess.DEVNULL, cwd=cwd)
            return (r.returncode, r.stdout)
        except (OSError, subprocess.SubprocessError):
            return None

    def list_sessions(self, project, settings=None):
        """Recent grok sessions for ``project`` as SessionRefs (cap 7).

        CLI-first (F2): ``grok sessions list -n N`` run **from the project
        directory** (cwd-scoped), parsed by ``parse_grok_session_list``. Remote
        projects run the same CLI over SSH in ``project.remote_cwd``. Defensive:
        a missing/failed CLI returns [].
        """
        binary = self._binary(settings) if settings is not None else 'grok'
        try:
            from remote_sessions import (
                host_profile_for_project, is_remote_project, list_remote_cli_sessions,
            )
            if is_remote_project(project) and settings is not None:
                prof = host_profile_for_project(settings, project)
                if prof is None:
                    return []
                return list_remote_cli_sessions(
                    prof, project,
                    [binary, 'sessions', 'list', '-n', '50'],
                    parse_grok_session_list,
                )
        except Exception:
            pass
        # Ask for a few extra rows; the parser caps to _SESSIONS_CAP.
        result = self._run([binary, 'sessions', 'list', '-n', '50'],
                           cwd=project.path)
        if result is not None:
            rc, out = result
            if rc == 0 and out and out.strip():
                return parse_grok_session_list(out)
        return []

# ---------------------------------------------------------------------------
# Registry.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# KimiAdapter — backend #3. Moonshot AI "Kimi Code" (binary ``kimi``).
# ---------------------------------------------------------------------------

def parse_kimi_session_index_lines(text):
    """Parse ``~/.kimi-code/session_index.jsonl`` into raw entry dicts.

    Each non-empty line is a JSON object with at least ``sessionId``,
    ``sessionDir``, and ``workDir``. Defensive: bad lines / non-dicts are
    skipped; never raises. Returns a list in file order (typically oldest
    first — callers re-order by ``updatedAt`` after loading state).
    """
    import json as _json
    out = []
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            entry = _json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(entry, dict):
            continue
        sid = entry.get('sessionId') or entry.get('session_id') or ''
        if not sid:
            continue
        out.append({
            'sessionId': str(sid),
            'sessionDir': str(entry.get('sessionDir') or entry.get('session_dir') or ''),
            'workDir': str(entry.get('workDir') or entry.get('work_dir') or ''),
        })
    return out


def _kimi_iso_to_epoch(value):
    """Parse a Kimi ISO-8601 timestamp (e.g. ``2026-07-17T07:19:54.816Z``) to
    epoch seconds. Defensive — returns 0 on any surprise."""
    if isinstance(value, (int, float)):
        # Already epoch? Treat ms vs s heuristically.
        v = float(value)
        if v > 1e12:  # ms
            return int(v / 1000)
        return int(v)
    if not isinstance(value, str) or not value.strip():
        return 0
    s = value.strip()
    # Strip trailing Z / timezone and fractional seconds for strptime.
    try:
        from datetime import datetime, timezone
        if s.endswith('Z'):
            s = s[:-1] + '+00:00'
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (ValueError, TypeError, OverflowError):
        return 0


def _normalize_workdir(path):
    """Strip trailing slashes for exact workDir match (except root ``/``)."""
    if not path:
        return ''
    p = str(path).replace('\\', '/')
    if p != '/':
        p = p.rstrip('/')
    return p


def session_ref_from_kimi_state(session_id, state_dict):
    """Build a ``SessionRef`` from a Kimi ``state.json`` dict.

    Uses ``title`` (or ``lastPrompt`` fallback) and ``updatedAt`` (or
    ``createdAt``). Never raises; missing fields degrade gracefully.
    """
    if not isinstance(state_dict, dict):
        state_dict = {}
    title = state_dict.get('title') or state_dict.get('lastPrompt') or ''
    last = state_dict.get('updatedAt')
    if last is None or last == '':
        last = state_dict.get('createdAt', 0)
    return SessionRef(
        id=str(session_id),
        title=str(title) if title is not None else '',
        last_active=_kimi_iso_to_epoch(last),
    )


def list_kimi_sessions_from_home(home, project_path, *, cap=_SESSIONS_CAP,
                                 realpath=None):
    """Storage-scan Kimi sessions under ``home/.kimi-code`` for ``project_path``.

    Reads ``session_index.jsonl``, keeps entries whose ``workDir`` matches
    ``project_path`` (trailing-slash-normalized; ``realpath`` when available),
    loads each matching ``state.json``, sorts newest-first by ``updatedAt``,
    caps at ``cap``. Never raises — any structural surprise → [].
    """
    import json as _json
    import os as _os
    if realpath is None:
        realpath = _os.path.realpath
    if not home or not project_path:
        return []
    index_path = _os.path.join(home, '.kimi-code', 'session_index.jsonl')
    try:
        with open(index_path, encoding='utf-8') as f:
            index_text = f.read()
    except OSError:
        return []
    entries = parse_kimi_session_index_lines(index_text)
    if not entries:
        return []
    try:
        target = _normalize_workdir(realpath(project_path))
    except OSError:
        target = _normalize_workdir(project_path)
    refs = []
    for entry in entries:
        wd = entry.get('workDir') or ''
        if not wd:
            continue
        try:
            same = _normalize_workdir(realpath(wd)) == target
        except OSError:
            same = _normalize_workdir(wd) == target
        if not same:
            continue
        sid = entry['sessionId']
        sdir = entry.get('sessionDir') or ''
        state = {}
        if sdir:
            state_path = _os.path.join(sdir, 'state.json')
            try:
                with open(state_path, encoding='utf-8') as f:
                    state = _json.load(f)
            except (OSError, ValueError, TypeError):
                state = {}
            if not isinstance(state, dict):
                state = {}
        refs.append(session_ref_from_kimi_state(sid, state))
    refs.sort(key=lambda r: r.last_active, reverse=True)
    return refs[:cap]


class KimiAdapter:
    """Moonshot AI "Kimi Code" adapter — backend #3, full capabilities.

    Spawn modes:
      * ``fresh``    — ``kimi``
      * ``continue`` — ``kimi -c`` under the signal trap, **without** a fresh
        fallback (``caps.continue_falls_back_to_fresh=False``). PROBED: when
        nothing is continuable, kimi itself starts a FRESH session inside the
        same process and exits 0 ("No sessions to continue under …; starting
        a fresh session."). A PM-level ``kimi -c || kimi`` would therefore be
        wrong (and unreachable on the success path). Model folds into the
        continue argv when set, even though there is no outer fallback half.
      * ``resume``   — ``kimi -S <id>`` (official ``--session``; prefer ``-S``
        over the hidden ``-r``/``--resume`` alias).

    Model: per-project model string passed as ``-m <value>`` when set — a Kimi
    config model alias (e.g. ``kimi-code/kimi-for-coding``). NO env injection,
    NO ccr — kimi reaches providers via its own ``~/.kimi-code/config.toml``.

    Sessions: NO ``kimi sessions list`` CLI. Contract is a storage-scan of
    ``~/.kimi-code/session_index.jsonl`` + per-session ``state.json``, filtered
    by exact ``workDir`` match to the project path.
    """
    id = 'kimi'
    display_name = 'Kimi Code'
    install_hint = (
        'Install: curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash'
    )
    install_command = (
        'curl -fsSL https://code.kimi.com/kimi-code/install.sh | bash'
    )
    caps = HarnessCaps(
        continue_=True,
        resume_by_id=True,
        sessions=True,
        rich_status=True,
        model_select=True,
        headless_json=True,
        # W5 probe 2026-08-05 (kimi 0.32.0 on the primary workstation):
        # ``kimi -p <prompt> --output-format stream-json`` one-shot works;
        # resume via ``-S <session_id>`` (same-cwd) works headlessly.
        # Note: ``-p`` cannot combine with ``--yolo`` (CLI error). headless_chat=True.
        headless_chat=True,
        # Probed: kimi -c already falls through to a fresh session itself and
        # exits 0 when nothing is continuable — PM must NOT wrap with || kimi.
        continue_falls_back_to_fresh=False,
    )

    def __init__(self, *, home=None):
        # ``home`` overrides ``~`` for session storage scan (tests).
        self._home = home

    # --- binary -----------------------------------------------------------

    def _binary(self, settings):
        """``harnesses['kimi']['binary']`` if set, else ``kimi``."""
        cfg = settings.harnesses.get('kimi') if isinstance(settings.harnesses, dict) else None
        if isinstance(cfg, dict):
            b = (cfg.get('binary') or '').strip()
            if b:
                return b
        return 'kimi'

    def _model_args(self, settings, project):
        """``['-m', value]`` for a set per-project model, else ``[]``."""
        model = settings.effective_model(project.path)
        if model and self.caps.model_select:
            return ['-m', model]
        return []

    # --- spawn contract ---------------------------------------------------

    def fresh_argv(self, settings, project):
        return [self._binary(settings)] + self._model_args(settings, project)

    def continue_argv(self, settings, project):
        # Model folds into the continue half even though there is no outer
        # fresh fallback (opencode/grok review-n3 precedent for the -m fold).
        return ([self._binary(settings)] + self._model_args(settings, project)
                + ['-c'])

    def resume_argv(self, settings, project, session_id):
        return ([self._binary(settings)] + self._model_args(settings, project)
                + ['-S', session_id])

    def spawn_plan(self, settings, project, mode, session_id=None):
        """Uniform spawn contract. kimi reaches providers via its own config,
        so env is always None. Continue uses the no-fallback wrapper (trap +
        exec continue only) because kimi already handles nothing-to-continue
        by starting a fresh session itself.
        """
        if mode == 'resume':
            if not session_id:
                raise ValueError("resume mode requires a session_id")
            argv = self.resume_argv(settings, project, session_id)
        elif mode == 'fresh':
            argv = self.fresh_argv(settings, project)
        elif mode == 'continue':
            argv = build_continue_wrapper(
                self.continue_argv(settings, project),
                self.fresh_argv(settings, project),
                fallback=self.caps.continue_falls_back_to_fresh,
            )
        else:
            raise ValueError(f"unknown spawn mode: {mode!r}")
        return SpawnPlan(argv=argv, env=None, fallback_reason=None)

    # --- headless contract (PAA scans + chat_turn) -------------------------

    def headless_plan(self, prompt, settings, project_path, *,
                      session_id=None, model=None,
                      tool_policy='legacy', timeout=None):
        """One-shot / resume via ``kimi -p`` (probed on the primary workstation 2026-08-05).

        Argv (verified against ``kimi --help`` + live one-shot)::

            [bin, '-p', prompt, '--output-format', 'stream-json']  # + -m / -S

        ``stream-json`` is the only structured output format (choices are
        ``text`` | ``stream-json``). Do **not** pass ``--yolo`` — CLI rejects
        ``-p`` + ``--yolo``. Model: explicit *model*, else
        ``settings.effective_model(project_path)``. Env always None.

        **Resume cwd contract:** ``-S <session_id>`` only works when the process
        cwd matches the session's ``workDir``. Kimi enforces that. Headless
        resume is therefore only valid for sessions created under the runner
        cwd — PAA uses ``default_paa_cwd`` →
        ``<projects_dir>/.project-admin-agent``. Do not pass a session_id from
        an interactive project terminal (different workDir) into headless.

        No verified read-only flag. A non-legacy ``tool_policy`` returns None
        so the caller can refuse instead of guessing argv.
        """
        if tool_policy not in (None, 'legacy'):
            return None
        binary = self._binary(settings)
        argv = [binary]
        if session_id:
            # Resume only valid when cwd == session workDir (see docstring).
            argv.extend(['-S', session_id])
        argv.extend(_headless_model_flag(
            settings, project_path, model,
            model_select=self.caps.model_select,
        ))
        argv.extend(['-p', prompt, '--output-format', 'stream-json'])
        plan_timeout = 30 if timeout is None else int(timeout)
        return HeadlessPlan(argv=argv, env=None, cwd=None, timeout=plan_timeout)

    def parse_headless_output(self, stdout: str) -> HeadlessResult:
        """Parse ``kimi -p --output-format stream-json`` NDJSON.

        Live shape: ``{"role":"assistant","content":...}`` text lines plus a
        trailing ``{"role":"meta","type":"session.resume_hint","session_id":...}``.
        Token counts are not present → tokens=0.

        **Resume cwd contract:** returned ``session_id`` is only resumable via
        ``headless_plan(..., session_id=...)`` when the next run uses the same
        cwd as this session's workDir (PAA: ``.project-admin-agent``). Cross-cwd
        resume will fail at the kimi CLI layer.
        """
        import json as _json
        texts = []
        sid = None
        saw_json = False
        for line in (stdout or '').splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = _json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            saw_json = True
            role = obj.get('role')
            if role == 'assistant':
                content = obj.get('content')
                if content is not None:
                    texts.append(str(content))
            elif role == 'meta' and obj.get('type') == 'session.resume_hint':
                s = obj.get('session_id')
                if s is not None and s != '':
                    sid = str(s)
        if not saw_json:
            return HeadlessResult(text=None, error='unparseable JSON')
        return HeadlessResult(
            text=''.join(texts), tokens=0, session_id=sid)

    # --- zellij path ------------------------------------------------------

    def zellij_continue_command(self, settings, project=None):
        """Flag-file content: ``kimi -c`` (optionally with ``-m``) alone —
        NO ``|| kimi`` tail, because continue_falls_back_to_fresh is False.
        """
        fallback = self.caps.continue_falls_back_to_fresh
        if project is None:
            return build_zellij_continue_command(
                [self._binary(settings), '-c'], [self._binary(settings)],
                fallback=fallback)
        return build_zellij_continue_command(
            self.continue_argv(settings, project),
            self.fresh_argv(settings, project),
            fallback=fallback,
        )

    def zellij_spawn_env(self, settings, project):
        """No env override for kimi — providers via its own config.toml."""
        return (None, None)

    # --- sessions contract ------------------------------------------------

    def list_sessions(self, project, settings=None):
        """Recent kimi sessions for ``project`` as SessionRefs (cap 7).

        Localhost: storage-scan of ``~/.kimi-code/session_index.jsonl`` +
        ``state.json``; filtered by exact ``workDir`` match.
        Remote: fetch the host's ``session_index.jsonl`` over SSH and match
        ``workDir`` to the project (titles degraded — no remote state.json).
        """
        try:
            from remote_sessions import (
                host_profile_for_project, is_remote_project, list_remote_kimi_sessions,
            )
            if is_remote_project(project) and settings is not None:
                prof = host_profile_for_project(settings, project)
                if prof is None:
                    return []
                return list_remote_kimi_sessions(prof, project)
        except Exception:
            pass
        import os as _os
        home = self._home if self._home is not None else _os.path.expanduser('~')
        return list_kimi_sessions_from_home(home, project.path)

# W5 (2026-08-05): OpencodeAdapter, GrokAdapter, and KimiAdapter now implement
# real headless_plan / parse_headless_output (probe-verified argv). Custom
# adapters without those methods still get stubs via register_adapter.


ADAPTERS = {
    'claude': ClaudeAdapter(),
    'opencode': OpencodeAdapter(),
    'grok': GrokAdapter(),
    'kimi': KimiAdapter(),
}

DEFAULT_HARNESS = 'claude'


def parse_remote_spawn(value) -> list[str]:
    """Turn a ``remote_spawn`` setting into local argv tokens.

    ``""`` and ``None`` mean no prefix. A string is split with ``shlex``
    (quotes work). A list or tuple is used as tokens. Unbalanced quotes
    become one token so a bad edit cannot crash a spawn.
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            return shlex.split(text)
        except ValueError:
            return [text]
    if isinstance(value, (list, tuple)):
        return [str(tok) for tok in value if str(tok).strip()]
    return []


def remote_spawn_prefix(adapter, settings) -> list[str]:
    """Local argv placed in front of ssh for an interactive remote session.

    ``settings.harnesses[<id>]['remote_spawn']`` wins when that key is
    present, including an empty string (no prefix). When the key is absent,
    the adapter's ``remote_spawn_prefix`` is used. Harnesses with no default
    spawn ssh alone. Capture SSH (health, session list, file reads) does
    not call this.
    """
    hid = getattr(adapter, 'id', '') or ''
    harnesses_map = getattr(settings, 'harnesses', None)
    if isinstance(harnesses_map, dict):
        cfg = harnesses_map.get(hid)
        if isinstance(cfg, dict) and 'remote_spawn' in cfg:
            return parse_remote_spawn(cfg.get('remote_spawn'))
    default = getattr(adapter, 'remote_spawn_prefix', ()) or ()
    if isinstance(default, str):
        return parse_remote_spawn(default)
    return parse_remote_spawn(list(default))


# ---------------------------------------------------------------------------
# Spawn-failure recovery copy (M-UX.10a dialog — pure, no GTK).
# ---------------------------------------------------------------------------

@dataclass
class SpawnFailureRecovery:
    """Copy targets for the missing-harness install dialog."""
    harness_id: str
    display_name: str
    binary: str
    host_label: str
    is_remote: bool
    install_command: str
    dialog_title: str
    dialog_body: str
    install_command_blurb: str
    ai_prompt_blurb: str


def harness_install_command(harness_id: str) -> str:
    """Return the official one-liner install command for a harness."""
    adapter = ADAPTERS.get(harness_id)
    if adapter is not None:
        cmd = getattr(adapter, 'install_command', '')
        if cmd:
            return cmd
    return ''


def build_spawn_failure_recovery(
    harness_id: str,
    *,
    binary: str,
    host_ssh_target: str | None = None,
) -> SpawnFailureRecovery:
    """Assemble dialog + clipboard blurbs for a missing-binary spawn failure."""
    adapter = ADAPTERS.get(harness_id)
    display = getattr(adapter, 'display_name', harness_id) if adapter else harness_id
    install_cmd = harness_install_command(harness_id)
    is_remote = bool((host_ssh_target or '').strip())
    host_label = (host_ssh_target or '').strip() or 'this machine'

    if is_remote:
        dialog_body = (
            f'{binary} was not found on {host_label}. '
            f'Install {display} on that host, then reopen the project.'
        )
        ai_intro = f'Install {display} on the remote host {host_label}.'
        ai_host_step = (
            f'SSH to {host_label}, run the install command, and confirm that '
            f'`{binary}` is available on PATH when done.'
        )
    else:
        dialog_body = (
            f'{binary} was not found on this machine. '
            f'Install {display} locally, then reopen the project.'
        )
        ai_intro = f'Install {display} on this machine (localhost).'
        ai_host_step = (
            f'Run the install command in a terminal and confirm that '
            f'`{binary}` is available on PATH when done.'
        )

    verify_line = (
        f'Please verify this is still the current official install command '
        f'for {display} (check the vendor documentation).'
    )
    if install_cmd:
        install_command_blurb = install_cmd
        ai_prompt_blurb = (
            f'{ai_intro}\n\n'
            f'Recommended install command:\n{install_cmd}\n\n'
            f'{verify_line} {ai_host_step}'
        )
    else:
        install_command_blurb = getattr(adapter, 'install_hint', '') if adapter else ''
        ai_prompt_blurb = (
            f'{ai_intro}\n\n'
            f'{getattr(adapter, "install_hint", "")}\n\n'
            f'{verify_line} {ai_host_step}'
        )

    return SpawnFailureRecovery(
        harness_id=harness_id,
        display_name=display,
        binary=binary,
        host_label=host_label,
        is_remote=is_remote,
        install_command=install_cmd,
        dialog_title=f'{display} not installed',
        dialog_body=dialog_body,
        install_command_blurb=install_command_blurb,
        ai_prompt_blurb=ai_prompt_blurb,
    )


# Ids that ship with ProjectMan. A custom/user-supplied adapter may NEVER claim
# one of these (M-P3.5): builtins win, no silent dict shadowing.
BUILTIN_HARNESS_IDS = frozenset(ADAPTERS)


def register_adapter(adapter):
    """Register a custom adapter, REFUSING any id collision (M-P3.5).

    The registry was a plain dict, so a custom adapter whose ``id`` equalled a
    builtin (``claude``/``opencode``) silently overwrote it — a custom 'claude'
    shadowed ``ClaudeAdapter`` with no warning. This is the only guarded entry
    point for adding adapters at runtime (settings-loaded customs go through it):
    it raises ``ValueError`` loudly on a collision rather than clobbering, so a
    builtin can never be replaced and two customs can't fight over one id.

    Precedence is explicit: builtins always win; a duplicate of ANY already
    registered id (builtin or a prior custom) is refused. Returns the registered
    adapter on success. (Builtins are wired into ``ADAPTERS`` at import time, not
    through this function.)

    Headless defaults: if the adapter lacks a callable ``headless_plan`` or
    ``parse_headless_output``, bind the same default stubs used by non-Claude
    builtins so callers never AttributeError. Default stubs do not count as
    "implemented" for ``adapter_implements_headless`` (resolve still falls back
    to claude).
    """
    import types as _types

    harness_id = getattr(adapter, 'id', None)
    if not harness_id:
        raise ValueError("adapter must declare a non-empty id")
    if harness_id in BUILTIN_HARNESS_IDS:
        raise ValueError(
            f"adapter id {harness_id!r} collides with a built-in harness; "
            "built-in adapters cannot be replaced"
        )
    if harness_id in ADAPTERS:
        raise ValueError(
            f"adapter id {harness_id!r} is already registered; "
            "ids must be unique"
        )

    # Same defaults as adapters without a real headless plan. Only attach
    # when missing so customs with real methods are left alone.
    if not callable(getattr(adapter, 'headless_plan', None)):
        adapter.headless_plan = _types.MethodType(_default_headless_plan, adapter)
    if not callable(getattr(adapter, 'parse_headless_output', None)):
        adapter.parse_headless_output = _types.MethodType(
            _default_parse_headless_output, adapter)

    ADAPTERS[harness_id] = adapter
    return adapter


def get_adapter(harness_id, settings=None):
    """Return the adapter for ``harness_id``, falling back when it's unknown.

    A registered id returns its adapter. An unknown id resolves to a FALLBACK so
    a stale session.json/settings override (e.g. pointing at a harness removed
    later) never breaks the spawn path. The fallback honors the M-P3.2 contract:

      * ``settings`` given → ``fallback_adapter(settings)`` (``harness_default``
        first, then first-available) — so the Claude-less promise holds even
        with a stale/bogus override: a fleet defaulting to opencode falls back
        to opencode, never silently to claude;
      * ``settings`` omitted → the legacy claude default, so single-arg callers
        keep today's exact behavior (the spawn path never breaks on a bad id).

    Callers that need to TELL the difference between "claude was asked for" and
    "X was asked for but is missing" use ``resolve_adapter`` instead (A6/m3);
    this function deliberately hides the miss.
    """
    hit = ADAPTERS.get(harness_id)
    if hit is not None:
        return hit
    if settings is not None:
        return fallback_adapter(settings)
    return ADAPTERS[DEFAULT_HARNESS]


# ---------------------------------------------------------------------------
# Settings → Harnesses page helpers (pure; tested in test_agents_settings_page.py).
# The bridge-install + doctor logic lives here so it is headless-testable and
# reused by both install.sh's intent and the GUI button.
# ---------------------------------------------------------------------------

def _grok_hook_json_transform(text, home):
    """F12b: rewrite the hook commands to the absolute installed script path.

    The repo copy of ``bridges/grok/projectman.json`` keeps the portable
    ``python3 ~/.grok/hooks/projectman-status.py`` form; the INSTALLED copy
    must not rely on grok shell-expanding ``~``, so install time rewrites every
    command to ``python3 /abs/home/.grok/hooks/projectman-status.py``. JSON-
    aware (parse → rewrite command fields → re-dump) so an exotic ``home`` path
    can never break the JSON encoding; unparseable content is returned
    untouched (copied verbatim — the selftest/bench would catch it).
    """
    import json as _json
    import os as _os
    script_abs = _os.path.join(home, '.grok', 'hooks', 'projectman-status.py')
    try:
        data = _json.loads(text)
    except (ValueError, TypeError):
        return text
    hooks = data.get('hooks') if isinstance(data, dict) else None
    if isinstance(hooks, dict):
        for matchers in hooks.values():
            if not isinstance(matchers, list):
                continue
            for matcher in matchers:
                cmds = matcher.get('hooks') if isinstance(matcher, dict) else None
                if not isinstance(cmds, list):
                    continue
                for cmd in cmds:
                    if isinstance(cmd, dict) and isinstance(cmd.get('command'), str):
                        cmd['command'] = cmd['command'].replace(
                            '~/.grok/hooks/projectman-status.py', script_abs)
    return _json.dumps(data, indent=2) + '\n'


# Per-harness bridge manifest (F12a): the ONE definition of what files constitute
# each harness's status bridge, shared by the GUI "Install bridge" button AND
# install.sh (which delegates here via ``python3 -c``). Each entry:
#   src        — source file within the app tree, (subdir, filename) under
#                ``bridges/``
#   dest       — destination path relative to $HOME
#   executable — ensure the exec bit on the installed file (grok runs the
#                status script directly)
#   transform  — optional ``f(text, home) -> text`` applied to the content at
#                install time (F12b: the grok JSON's absolute-path rewrite);
#                idempotency compares the TRANSFORMED content to the dest.
_BRIDGE_MANIFEST = {
    'opencode': [
        {'src': ('opencode', 'projectman.js'),
         'dest': '.config/opencode/plugins/projectman.js',
         'executable': False, 'transform': None},
    ],
    'grok': [
        {'src': ('grok', 'projectman.json'),
         'dest': '.grok/hooks/projectman.json',
         'executable': False, 'transform': _grok_hook_json_transform},
        {'src': ('grok', 'projectman-status.py'),
         'dest': '.grok/hooks/projectman-status.py',
         'executable': True, 'transform': None},
    ],
    # Kimi: status script only in the file manifest. Hooks live as [[hooks]]
    # tables inside ~/.kimi-code/config.toml (no separate hooks JSON), so
    # install_harness_bridge / bridge_state call ensure_kimi_hooks_registered
    # as a post-install step after the file copy.
    'kimi': [
        {'src': ('kimi', 'projectman-status.py'),
         'dest': '.kimi-code/hooks/projectman-status.py',
         'executable': True, 'transform': None},
    ],
}


def harness_bridge_source(app_dir, harness_id):
    """Absolute path to ``harness_id``'s PRIMARY status-bridge source, or None.

    ``app_dir`` is the installed/app directory (``bridges/`` lives under it).
    The primary source is the manifest's first entry (the hook/plugin
    definition); the Settings page uses this for "does this harness have an
    installable bridge". Returns None when the harness has no bridge or the
    primary file is absent.
    """
    import os as _os
    manifest = _BRIDGE_MANIFEST.get(harness_id)
    if not manifest:
        return None
    path = _os.path.join(app_dir, 'bridges', *manifest[0]['src'])
    return path if _os.path.exists(path) else None


def install_harness_bridge(app_dir, harness_id, *, home=None):
    """Install ``harness_id``'s status bridge — ALL its files — idempotently.

    F12a: the install is manifest-driven and multi-file (grok = hook JSON +
    executable status script; opencode = one plugin file), and this one
    function is the shared machinery behind BOTH the GUI button and
    install.sh's bridge steps — no second copy of the file list exists.
    Per-file: content is transformed when the manifest says so (F12b — the
    grok JSON gets its commands rewritten to the absolute installed script
    path), compared against the existing dest (transformed-source vs dest, so
    the rewrite stays idempotent), copied when missing/different, and given
    the exec bit when required.

    Returns ``'installed'`` (something was written/repaired) | ``'already'``
    (every file present, current, and correctly executable) | ``'no-bridge'``
    | ``'missing-source'`` (ANY manifest source absent → nothing installed) |
    ``'error'``. ``home`` overrides ``~`` for tests.
    """
    import os as _os
    if home is None:
        home = _os.path.expanduser('~')
    manifest = _BRIDGE_MANIFEST.get(harness_id)
    if not manifest:
        return 'no-bridge'
    # Resolve and read every source first: a partial bridge must never land.
    plans = []
    for spec in manifest:
        src = _os.path.join(app_dir, 'bridges', *spec['src'])
        if not _os.path.exists(src):
            return 'missing-source'
        plans.append((src, spec))
    changed = False
    try:
        for src, spec in plans:
            with open(src, 'rb') as f:
                content = f.read()
            transform = spec.get('transform')
            if transform is not None:
                content = transform(content.decode('utf-8'), home).encode('utf-8')
            dest = _os.path.join(home, spec['dest'])
            _os.makedirs(_os.path.dirname(dest), exist_ok=True)
            same = False
            if _os.path.exists(dest):
                with open(dest, 'rb') as f:
                    same = f.read() == content
            if not same:
                with open(dest, 'wb') as f:
                    f.write(content)
                changed = True
            if spec.get('executable'):
                mode = _os.stat(dest).st_mode
                if not (mode & 0o111):
                    _os.chmod(dest, mode | 0o111)
                    changed = True  # repairing a lost exec bit is a change
        result = 'installed' if changed else 'already'
        # Kimi post-step: merge [[hooks]] into config.toml (idempotent).
        if harness_id == 'kimi':
            try:
                from bridges.kimi.register_hooks import ensure_kimi_hooks_registered
                hook_result = ensure_kimi_hooks_registered(home=home)
            except Exception:
                # Fall back to a path-based import when running from install.sh
                # with app_dir on sys.path but bridges not as a package.
                try:
                    import importlib.util as _ilu
                    reg_path = _os.path.join(
                        app_dir, 'bridges', 'kimi', 'register_hooks.py')
                    spec = _ilu.spec_from_file_location(
                        'kimi_register_hooks', reg_path)
                    mod = _ilu.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    hook_result = mod.ensure_kimi_hooks_registered(home=home)
                except Exception:
                    hook_result = 'error'
            if hook_result == 'error':
                # Half-install is not success: script may be written but hooks
                # never registered → status bridge will never fire.
                return 'error'
            if hook_result == 'installed':
                result = 'installed'
        return result
    except OSError:
        return 'error'


def bridge_state(app_dir, harness_id, *, home=None):
    """Report a harness's installed-bridge state WITHOUT installing (M-UX.8/C5).

    The Settings → Harnesses bridge button claimed "Install bridge" even when the
    bridge was already installed and current (sweep F8 — C5 SHOWN ≠ ACTUAL).
    This is the read-only twin of ``install_harness_bridge``: it runs the SAME
    manifest comparison (transformed source vs dest, exec-bit check) but copies
    nothing, so the button can reflect machine state. Returns one of:

      * ``'no-bridge'``      — the harness ships no status bridge;
      * ``'missing-source'`` — a manifest source file is absent from the app tree
                               (can't install → button offers install but warns);
      * ``'current'``        — every file present, content-identical, exec bits
                               correct (button: "Bridge installed ✓" / "Reinstall");
      * ``'stale'``          — at least one file missing/different/non-executable
                               (button: "Update bridge" or "Install bridge").

    Defensive: an unreadable dest is treated as stale (re-install will repair);
    never raises.
    """
    import os as _os
    if home is None:
        home = _os.path.expanduser('~')
    manifest = _BRIDGE_MANIFEST.get(harness_id)
    if not manifest:
        return 'no-bridge'
    any_present = False
    all_current = True
    for spec in manifest:
        src = _os.path.join(app_dir, 'bridges', *spec['src'])
        if not _os.path.exists(src):
            return 'missing-source'
        try:
            with open(src, 'rb') as f:
                content = f.read()
            transform = spec.get('transform')
            if transform is not None:
                content = transform(content.decode('utf-8'), home).encode('utf-8')
        except OSError:
            return 'missing-source'
        dest = _os.path.join(home, spec['dest'])
        if not _os.path.exists(dest):
            all_current = False
            continue
        any_present = True
        try:
            with open(dest, 'rb') as f:
                if f.read() != content:
                    all_current = False
                    continue
        except OSError:
            all_current = False
            continue
        if spec.get('executable'):
            try:
                if not (_os.stat(dest).st_mode & 0o111):
                    all_current = False
            except OSError:
                all_current = False
    if all_current and any_present:
        # Kimi also needs [[hooks]] registered in config.toml.
        if harness_id == 'kimi':
            try:
                from bridges.kimi.register_hooks import kimi_hooks_are_registered
                if not kimi_hooks_are_registered(home=home):
                    return 'stale'
            except Exception:
                try:
                    import importlib.util as _ilu
                    reg_path = _os.path.join(
                        app_dir, 'bridges', 'kimi', 'register_hooks.py')
                    spec = _ilu.spec_from_file_location(
                        'kimi_register_hooks', reg_path)
                    mod = _ilu.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    if not mod.kimi_hooks_are_registered(home=home):
                        return 'stale'
                except Exception:
                    return 'stale'
        return 'current'
    return 'stale'


def bridge_button_labels(state):
    """Map a ``bridge_state`` result to (button label, row subtitle) (M-UX.8).

    Pure presentation so the three labels are unit-pinnable without GTK:

      * ``current``        → ("Reinstall",      "Bridge installed ✓")
      * ``stale``          → ("Update bridge",  "Some files missing or out of date")
      * ``missing-source`` → ("Install bridge", "Bridge source not found in the app directory")
      * ``no-bridge``/else → ("Install bridge", "This harness ships a status bridge")
    """
    if state == 'current':
        return ('Reinstall', 'Bridge installed ✓')
    if state == 'stale':
        return ('Update bridge', 'Some files are missing or out of date')
    if state == 'missing-source':
        return ('Install bridge', 'Bridge source not found in the app directory')
    return ('Install bridge', 'Install the status bridge plugin')


def harness_doctor(settings, harness_id, *, run_fn=None):
    """Doctor-lite: resolve the harness's binary and run ``<binary> --version``.

    Returns ``(ok: bool, detail: str)``. ``ok`` is True when the binary runs and
    exits 0; ``detail`` is the first stdout line (the version) or an error
    summary. ``run_fn(argv) -> (rc, stdout)`` is injectable for tests; the
    default shells out with a short timeout and never raises. Full doctor
    (sessions dir, bridge presence) is P3.
    """
    adapter = ADAPTERS.get(harness_id)
    # Resolve the binary the same way the adapter would.
    if harness_id == 'claude':
        binary = settings.resolved_claude_binary
    elif adapter is not None and hasattr(adapter, '_binary'):
        binary = adapter._binary(settings)
    else:
        binary = harness_id
    if run_fn is None:
        def run_fn(argv):
            import subprocess
            try:
                # Bare harness names (``kimi``, ``grok``) live under installer
                # bin dirs often missing from a GUI process PATH.
                r = subprocess.run(
                    argv, capture_output=True, text=True,
                    timeout=5, stdin=subprocess.DEVNULL,
                    env=with_harness_path(),
                )
                return (r.returncode, r.stdout)
            except (OSError, subprocess.SubprocessError):
                return None
    result = run_fn([binary, '--version'])
    if result is None:
        return (False, f'{binary}: not found or not runnable')
    rc, out = result
    first = (out or '').strip().splitlines()
    detail = first[0] if first else ''
    if rc == 0:
        return (True, detail or 'ok')
    return (False, detail or f'{binary}: exited {rc}')


def fallback_adapter(settings=None):
    """The adapter to use when a requested harness isn't available (M-P3.2).

    The Claude-less promise must hold even when the requested harness is missing,
    so the fallback is NOT hardcoded to claude. Resolution order:

      1. ``settings.harness_default`` if it is a registered adapter — the user's
         chosen default is the natural fallback;
      2. otherwise the first registered adapter in insertion order — so a fleet
         with claude removed still resolves to *something* real;
      3. only if the registry is somehow empty, ``ADAPTERS[DEFAULT_HARNESS]`` (the
         legacy claude default) as a last resort.

    ``settings`` is optional: without it (or with an unregistered/blank default)
    the order degrades to "first-available", which on the shipped registry is
    claude — so callers that pass no settings keep today's behavior.
    """
    if settings is not None:
        default_id = getattr(settings, 'harness_default', '') or ''
        if default_id and default_id in ADAPTERS:
            return ADAPTERS[default_id]
    for adapter in ADAPTERS.values():
        return adapter
    return ADAPTERS[DEFAULT_HARNESS]


def resolve_adapter(harness_id, settings=None):
    """Resolve ``harness_id`` to ``(adapter, missing_name)`` (A6/m3, M-P3.2).

    Distinguishes default-resolution from named-but-missing so the UI can warn:

      * known id (incl. an explicit ``'claude'``) → ``(adapter, None)``
      * a falsy id (``''``/``None`` — "use the default") →
        ``(fallback_adapter(settings), None)``; no name was requested, so
        nothing is missing.
      * a non-empty id with no registered adapter →
        ``(fallback_adapter(settings), <that id>)``; ``missing_name`` is the
        unknown id the caller asked for, so window.py can show a one-shot
        "harness 'X' not available — using <actual fallback>" toast.

    The fallback is NO LONGER hardcoded to claude (M-P3.2): it follows
    ``settings.harness_default`` then first-available, so the returned adapter is
    the harness that will ACTUALLY run — the toast names it truthfully. The
    returned adapter is always usable; only the diagnostic differs from
    ``get_adapter``. ``settings`` is optional so legacy single-arg callers keep
    the first-available (claude, on the shipped registry) fallback.
    """
    if harness_id and harness_id in ADAPTERS:
        return ADAPTERS[harness_id], None
    if not harness_id:
        return fallback_adapter(settings), None
    return fallback_adapter(settings), harness_id
