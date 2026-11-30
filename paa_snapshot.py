"""Render ``.system/project-snapshot.md`` without blocking the GTK thread.

Stdlib only. ``gather-context.sh`` execs the deployed copy with
``sys.path[0]`` set to ``.system/``, which is not the ProjectMan tree.
A project-module import there makes the script exit non-zero.
"""

from __future__ import annotations

import datetime
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

GIT_CALL_TIMEOUT_SEC = 1.0
GIT_BUDGET_SEC = 2.0

_DEPLOYED_TAIL = os.path.join(
    '.project-admin-agent', '.system', 'paa_snapshot.py')
_RENDER_KEYS = ('history_path', 'status_dir', 'run_git', 'now', 'monotonic')


def _home_history_path():
    return os.path.join(os.path.expanduser('~'), '.claude', 'history.jsonl')


def _home_status_dir():
    return os.path.join(
        os.path.expanduser('~'), '.claude', 'projectman', 'status')


def _kill_git_group(pid):
    """Kill a timed-out git process group.

    ``subprocess.run`` reaps the direct child. Helpers it already spawned
    (and a leftover ``index.lock``) survive unless the group is signalled.
    """
    if not isinstance(pid, int) or pid <= 0:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, ChildProcessError):
        pass
    try:
        os.waitpid(pid, 0)
    except (ProcessLookupError, ChildProcessError):
        pass


def default_run_git(argv, cwd, timeout):
    """Run one git command. Re-raise ``TimeoutExpired`` after killing the group."""
    captured = {}
    ident = threading.get_ident()
    original_popen = subprocess.Popen

    class _CapturingPopen(original_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if threading.get_ident() == ident and 'pid' not in captured:
                captured['pid'] = self.pid

    subprocess.Popen = _CapturingPopen
    try:
        try:
            return subprocess.run(
                argv,
                cwd=cwd,
                timeout=timeout,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            pid = getattr(exc, 'pid', None) or captured.get('pid')
            _kill_git_group(pid)
            raise
    finally:
        subprocess.Popen = original_popen


def _as_text(data):
    if data is None:
        return ''
    if isinstance(data, bytes):
        return data.decode('utf-8', 'replace')
    if isinstance(data, str):
        return data
    return ''


def _visible_dir_names(parent):
    """Immediate child directories whose names do not start with ``.``."""
    if not parent or not os.path.isdir(parent):
        return []
    names = []
    try:
        entries = os.scandir(parent)
    except OSError:
        return []
    with entries:
        for ent in entries:
            if ent.name.startswith('.'):
                continue
            try:
                is_dir = ent.is_dir()
            except OSError:
                continue
            if is_dir:
                names.append(ent.name)
    return sorted(names)


def _history_last(history_path):
    """Map project path → max history timestamp (ms). Malformed lines are skipped."""
    last = {}
    if not history_path or not os.path.isfile(history_path):
        return last
    try:
        handle = open(history_path, 'r', encoding='utf-8', errors='replace')
    except OSError:
        return last
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            project = obj.get('project')
            if not isinstance(project, str):
                continue
            ts = obj.get('timestamp', 0)
            if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                ts = 0
            prev = last.get(project)
            if prev is None or ts > prev:
                last[project] = ts
    return last


def _numeric_ts(value):
    """Status ``ts``. Non-numeric values count as 0 for that file only."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return float(value)


def _status_best(status_dir):
    """Map cwd → (ts, state). One bad file does not abort the scan."""
    best = {}
    if not status_dir or not os.path.isdir(status_dir):
        return best
    try:
        entries = os.scandir(status_dir)
    except OSError:
        return best
    with entries:
        for ent in entries:
            if not ent.name.endswith('.json'):
                continue
            try:
                if not ent.is_file():
                    continue
                with open(ent.path, 'r', encoding='utf-8', errors='replace') as handle:
                    data = json.load(handle)
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            cwd = data.get('cwd')
            if not isinstance(cwd, str):
                continue
            ts_num = _numeric_ts(data.get('ts', 0))
            state = data.get('state', '')
            if not isinstance(state, str):
                state = ''
            prev = best.get(cwd)
            if prev is None or ts_num > prev[0]:
                best[cwd] = (ts_num, state)
    return best


def _last_tag(ts):
    # The shell's ``if ts`` skips 0. fromtimestamp(0) is 1969-12-31 locally.
    if not ts:
        return ''
    try:
        day = datetime.datetime.fromtimestamp(ts / 1000).strftime('%Y-%m-%d')
    except (OverflowError, OSError, ValueError):
        return ''
    return f' [last:{day}]'


def _active_tag(state):
    if state in ('working', 'waiting'):
        return f' [ACTIVE:{state}]'
    return ''


def _git_argv(project_dir, *git_args):
    return ['git', '-C', project_dir, '--no-optional-locks', *git_args]


def _allowance(clock, deadline):
    now = clock()
    if now >= deadline:
        return None
    remaining = min(GIT_CALL_TIMEOUT_SEC, deadline - now)
    if remaining <= 0:
        return None
    return remaining


def _git_tag(project_dir, run_git, clock, deadline):
    """One git tag, including the leading space. Budget and timeout are exclusive."""
    remaining = _allowance(clock, deadline)
    if remaining is None:
        return ' [git:budget]'
    rev_argv = _git_argv(project_dir, 'rev-parse', '--abbrev-ref', 'HEAD')
    try:
        rev = run_git(rev_argv, project_dir, remaining)
    except (subprocess.TimeoutExpired, OSError):
        return ' [git:timeout]'
    remaining = _allowance(clock, deadline)
    if remaining is None:
        return ' [git:budget]'
    status_argv = _git_argv(project_dir, 'status', '--porcelain')
    try:
        status = run_git(status_argv, project_dir, remaining)
    except (subprocess.TimeoutExpired, OSError):
        return ' [git:timeout]'
    # Non-zero git exits still use stdout. Only the exceptions above are timeouts.
    branch = _as_text(getattr(rev, 'stdout', None)).strip()
    dirty = sum(
        1 for line in _as_text(getattr(status, 'stdout', None)).splitlines() if line
    )
    if dirty > 0:
        return f' [git:{branch} +{dirty}]'
    return f' [git:{branch}]'


def render_snapshot(
    projects_dir,
    *,
    history_path=None,
    status_dir=None,
    run_git=None,
    now=None,
    monotonic=None,
):
    """Return the snapshot text. Does not write a file."""
    if run_git is None:
        run_git = default_run_git
    if now is None:
        now = datetime.datetime.now().astimezone()
    clock = time.monotonic if monotonic is None else monotonic
    history = _history_last(history_path)
    status = _status_best(status_dir)
    deadline = clock() + GIT_BUDGET_SEC

    active = _visible_dir_names(projects_dir)
    archived = _visible_dir_names(os.path.join(projects_dir, '.archive'))
    lines = [
        '# Project Snapshot',
        '',
        f'Generated: {now.isoformat(timespec="seconds")}',
        '',
        '## Active Projects',
        '',
    ]
    for name in active:
        proj = os.path.join(projects_dir, name)
        tags = ''
        if os.path.isdir(os.path.join(proj, '.git')):
            tags += _git_tag(proj, run_git, clock, deadline)
        if not os.path.isfile(os.path.join(proj, 'AGENTS.md')):
            tags += ' [NO AGENTS.md]'
        tags += _last_tag(history.get(proj, 0))
        _ts, state = status.get(proj, (0, ''))
        tags += _active_tag(state)
        lines.append(f'- **{name}**{tags}')
    lines.append('')
    lines.append('## Archived Projects')
    lines.append('')
    if not archived:
        lines.append('(none)')
    else:
        for name in archived:
            lines.append(f'- {name}')
    lines.append('')
    lines.append('## Summary')
    lines.append('')
    lines.append(f'- Active: {len(active)}')
    lines.append(f'- Archived: {len(archived)}')
    return '\n'.join(lines) + '\n'


def _prepare_dest_dir(projects_dir, dest):
    """Create ``dirname(dest)`` unless that would create ``.project-admin-agent``.

    Returns False when the caller must not write. A missing
    ``.project-admin-agent`` is not created: it is an immediate child of the
    directory ``ProjectsWatcher`` monitors.
    """
    paa = os.path.abspath(os.path.join(projects_dir, '.project-admin-agent'))
    under_paa = dest == paa or dest.startswith(paa + os.sep)
    if under_paa and not os.path.isdir(paa):
        return False
    parent = os.path.dirname(dest)
    if os.path.isdir(parent):
        return True
    if under_paa and not os.path.isdir(paa):
        return False
    os.makedirs(parent, exist_ok=True)
    return True


def _atomic_write(dest, text):
    """Replace ``dest`` atomically. Never open ``dest`` for writing."""
    dest_dir = os.path.dirname(dest)
    fd, tmp_name = tempfile.mkstemp(dir=dest_dir)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', errors='surrogateescape') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_snapshot(projects_dir, dest, **render_kwargs):
    """Render, then atomically replace ``dest``. ``dest`` is required."""
    dest = os.path.abspath(dest)
    if not _prepare_dest_dir(projects_dir, dest):
        return
    text = render_snapshot(projects_dir, **render_kwargs)
    _atomic_write(dest, text)


class SnapshotScheduler:
    """Coalesce snapshot writes onto one daemon thread.

    Lost-wakeup safe: the flag update and the decision to start a thread
    share one lock. The thread is started only after that lock is released.
    """

    def __init__(self, *, logger=None):
        self._lock = threading.Lock()
        self._projects_dir = None
        self._dest = None
        self._again = False
        self._running = False
        self._thread = None
        self._logger = logger
        self._render_kwargs = {}

    def schedule(self, projects_dir, dest, **kwargs):
        unknown = set(kwargs) - set(_RENDER_KEYS) - {'logger'}
        if unknown:
            raise TypeError(
                f'unexpected snapshot kwargs: {sorted(unknown)}')
        thread = None
        with self._lock:
            self._projects_dir = projects_dir
            self._dest = dest
            logger = kwargs.pop('logger', None)
            if logger is not None:
                self._logger = logger
            for key in _RENDER_KEYS:
                if key in kwargs:
                    self._render_kwargs[key] = kwargs[key]
            self._again = True
            if self._running:
                return
            self._running = True
            thread = threading.Thread(
                target=self._loop, name='paa-snapshot', daemon=True)
            self._thread = thread
        try:
            thread.start()
        except Exception:
            with self._lock:
                if self._thread is thread:
                    self._running = False
            raise

    def _loop(self):
        while True:
            with self._lock:
                if not self._again:
                    self._running = False
                    return
                self._again = False
                projects_dir = self._projects_dir
                dest = self._dest
                logger = self._logger
                render_kwargs = dict(self._render_kwargs)
            render_kwargs.setdefault('history_path', _home_history_path())
            render_kwargs.setdefault('status_dir', _home_status_dir())
            try:
                write_snapshot(projects_dir, dest, **render_kwargs)
            except Exception as exc:
                try:
                    if logger:
                        logger(exc)
                except Exception:
                    pass

    def join(self, timeout=None):
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)


_shared_lock = threading.Lock()
_shared_scheduler = None


def _shared():
    global _shared_scheduler
    with _shared_lock:
        if _shared_scheduler is None:
            _shared_scheduler = SnapshotScheduler()
        return _shared_scheduler


def schedule_snapshot(projects_dir, *, dest, scheduler=None, **kwargs):
    """Queue a snapshot write and return. Does not join, run git, or write."""
    if scheduler is None:
        scheduler = _shared()
    scheduler.schedule(projects_dir, dest, **kwargs)


def refresh_paa_snapshot(projects_dir, *, scheduler=None, **kwargs):
    """UI entry. Returns without waiting for git, parsing, or the file write.

    No-op unless ``<projects_dir>/.project-admin-agent`` is a directory.
    Does not create that directory and does not look for ``gather-context.sh``.
    """
    paa_dir = os.path.join(projects_dir, '.project-admin-agent')
    if not os.path.isdir(paa_dir):
        return
    dest = os.path.join(paa_dir, '.system', 'project-snapshot.md')
    schedule_snapshot(projects_dir, dest=dest, scheduler=scheduler, **kwargs)


def _is_deployed_script(path):
    # Three dirnames from ``<projects>/projectman/paa_snapshot.py`` land on
    # ``~/.ProjectMan``, not the projects directory. Only the deployed path
    # may infer projects_dir.
    return path.endswith(os.sep + _DEPLOYED_TAIL)


def main():
    path = os.path.realpath(__file__)
    if not _is_deployed_script(path):
        return 2
    script_dir = os.path.dirname(path)
    projects_dir = os.path.dirname(os.path.dirname(script_dir))
    dest = os.path.join(script_dir, 'project-snapshot.md')
    write_snapshot(
        projects_dir,
        dest,
        history_path=_home_history_path(),
        status_dir=_home_status_dir(),
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
