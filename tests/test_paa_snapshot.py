"""Snapshot renderer and scheduler. No GTK. Tmp paths only."""

import builtins
import datetime
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import paa_snapshot
from paa_deploy import deploy_paa_harness


_ROOT = Path(__file__).resolve().parents[1]
_PKG = _ROOT / 'paa'


def _cp(stdout=b'', rc=0, argv=None):
    return subprocess.CompletedProcess(argv or ['git'], rc, stdout=stdout)


def _names(snapshot, name):
    prefix_active = f'- **{name}**'
    prefix_arch = f'- {name}'
    for line in snapshot.splitlines():
        if line.startswith(prefix_active) or line == prefix_arch:
            return line
    raise AssertionError(f'{name} missing from snapshot:\n{snapshot}')


def _render(projects, **kwargs):
    kwargs.setdefault('history_path', None)
    kwargs.setdefault('status_dir', None)
    kwargs.setdefault('run_git', lambda argv, cwd, timeout: _cp())
    return paa_snapshot.render_snapshot(str(projects), **kwargs)


def test_git_budget_constants():
    assert paa_snapshot.GIT_CALL_TIMEOUT_SEC == 1.0
    assert paa_snapshot.GIT_BUDGET_SEC == 2.0


def test_shape_lists_visible_projects_only(tmp_path):
    projects = tmp_path / 'projects'
    projects.mkdir()
    (projects / 'alpha').mkdir()
    (projects / 'beta').mkdir()
    (projects / '.hidden').mkdir()
    (projects / '.project-admin-agent').mkdir()
    (projects / 'README').write_text('not a project\n')
    archive = projects / '.archive'
    archive.mkdir()
    (archive / 'old-one').mkdir()
    (archive / '.secret-old').mkdir()
    now = datetime.datetime(
        2026, 10, 22, 8, 15, 26,
        tzinfo=datetime.timezone(datetime.timedelta(hours=-5)),
    )
    text = _render(projects, now=now)
    assert 'Generated: 2026-10-22T08:15:26-05:00\n' in text
    assert '2026-10-22T08:15:26.' not in text
    assert 'alpha' in text
    assert 'beta' in text
    assert 'old-one' in text
    assert '- Active: 2' in text
    assert '- Archived: 1' in text
    assert '.hidden' not in text
    assert '.secret-old' not in text
    assert '.archive' not in text
    assert '.project-admin-agent' not in text
    assert 'README' not in text
    assert '(none)' not in text
    assert _names(text, 'old-one') == '- old-one'


def test_shape_none_when_archive_empty(tmp_path):
    projects = tmp_path / 'projects'
    projects.mkdir()
    (projects / 'alpha').mkdir()
    (projects / 'beta').mkdir()
    (projects / '.archive').mkdir()
    text = _render(projects)
    assert '(none)' in text
    assert '- Active: 2' in text
    assert '- Archived: 0' in text

    projects2 = tmp_path / 'projects2'
    projects2.mkdir()
    (projects2 / 'only').mkdir()
    text2 = _render(projects2)
    assert '(none)' in text2
    assert '- Archived: 0' in text2


def test_tags_agents_git_history_and_status(tmp_path):
    projects = tmp_path / 'projects'
    projects.mkdir()
    dirty = projects / 'dirty'
    dirty.mkdir()
    (dirty / '.git').mkdir()
    clean = projects / 'clean'
    clean.mkdir()
    (clean / '.git').mkdir()
    (clean / 'AGENTS.md').write_text('# clean\n')
    linkgit = projects / 'linkgit'
    linkgit.mkdir()
    (linkgit / '.git').write_text('gitdir: /somewhere\n')
    broken = projects / 'broken'
    broken.mkdir()
    (broken / '.git').mkdir()
    dated = projects / 'dated'
    dated.mkdir()
    dated_extra = projects / 'dated-extra'
    dated_extra.mkdir()
    zero = projects / 'zero'
    zero.mkdir()
    missing = projects / 'missing'
    missing.mkdir()
    foo = projects / 'foo'
    foo.mkdir()
    foo_bar = projects / 'foo-bar'
    foo_bar.mkdir()
    gamma = projects / 'gamma'
    gamma.mkdir()
    badts = projects / 'badts'
    badts.mkdir()

    old_tz = os.environ.get('TZ')
    os.environ['TZ'] = 'America/Chicago'
    time.tzset()
    try:
        older = datetime.datetime(
            2026, 1, 15, 3, 30, tzinfo=datetime.timezone.utc)
        newer = datetime.datetime(
            2026, 1, 16, 3, 30, tzinfo=datetime.timezone.utc)
        older_ms = int(older.timestamp() * 1000)
        newer_ms = int(newer.timestamp() * 1000)
        chicago = datetime.datetime.fromtimestamp(
            newer_ms / 1000).strftime('%Y-%m-%d')
        older_chicago = datetime.datetime.fromtimestamp(
            older_ms / 1000).strftime('%Y-%m-%d')
        utc_day = datetime.datetime.fromtimestamp(
            newer_ms / 1000, datetime.timezone.utc).strftime('%Y-%m-%d')
        assert chicago != utc_day
        assert older_chicago != chicago

        history = tmp_path / 'history.jsonl'
        dated_path = str(dated)
        history.write_text(
            '\n'.join([
                '{not json',
                json.dumps({'project': dated_path, 'timestamp': older_ms}),
                json.dumps({'project': dated_path, 'timestamp': newer_ms}),
                json.dumps({'project': str(zero), 'timestamp': 0}),
                json.dumps({'project': str(missing)}),
                json.dumps({
                    'project': str(dated_extra),
                    'timestamp': older_ms,
                    'note': dated_path,
                }),
            ]) + '\n'
        )

        status_dir = tmp_path / 'status'
        status_dir.mkdir()
        (status_dir / 'bad.json').write_text('{not json')
        (status_dir / 'foo-low.json').write_text(json.dumps({
            'cwd': str(foo), 'state': 'waiting', 'ts': 1,
        }))
        (status_dir / 'foo-high.json').write_text(json.dumps({
            'cwd': str(foo), 'state': 'working', 'ts': 9,
        }))
        (status_dir / 'foo-bar.json').write_text(json.dumps({
            'cwd': str(foo_bar), 'state': 'waiting', 'ts': 4,
        }))
        (status_dir / 'foo-extra.json').write_text(json.dumps({
            'cwd': str(foo) + '-extra', 'state': 'working', 'ts': 100,
        }))
        (status_dir / 'gamma-low.json').write_text(json.dumps({
            'cwd': str(gamma), 'state': 'working', 'ts': 1,
        }))
        (status_dir / 'gamma-high.json').write_text(json.dumps({
            'cwd': str(gamma), 'state': 'done', 'ts': 50,
        }))
        (status_dir / 'badts-junk.json').write_text(json.dumps({
            'cwd': str(badts), 'state': 'waiting', 'ts': 'nope',
        }))
        (status_dir / 'badts-ok.json').write_text(json.dumps({
            'cwd': str(badts), 'state': 'working', 'ts': 3,
        }))
        (status_dir / 'idle.json').write_text(json.dumps({
            'cwd': str(clean), 'state': 'idle', 'ts': 8,
        }))

        calls = []

        def run_git(argv, cwd, timeout):
            calls.append((os.path.basename(cwd), argv))
            if cwd == str(broken):
                if 'rev-parse' in argv:
                    return _cp(b'', rc=1, argv=argv)
                return _cp(b'', rc=1, argv=argv)
            if cwd == str(dirty):
                if 'rev-parse' in argv:
                    return _cp(b'main\n', argv=argv)
                return _cp(b' M a\n?? b\n', argv=argv)
            if 'rev-parse' in argv:
                return _cp(b'main\n', argv=argv)
            return _cp(b'', argv=argv)

        now = datetime.datetime(
            2026, 10, 22, 8, 15, 26,
            tzinfo=datetime.timezone(datetime.timedelta(hours=-5)),
        )
        text = paa_snapshot.render_snapshot(
            str(projects),
            history_path=str(history),
            status_dir=str(status_dir),
            run_git=run_git,
            now=now,
        )
    finally:
        if old_tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = old_tz
        time.tzset()

    dirty_line = _names(text, 'dirty')
    assert '[git:main +2]' in dirty_line
    assert '[NO AGENTS.md]' in dirty_line
    clean_line = _names(text, 'clean')
    assert '[git:main]' in clean_line
    assert '+0' not in clean_line
    assert 'NO AGENTS.md' not in clean_line
    assert '[ACTIVE:' not in clean_line
    link_line = _names(text, 'linkgit')
    assert '[git:' not in link_line
    broken_line = _names(text, 'broken')
    assert '[git:]' in broken_line
    assert '[git:timeout]' not in broken_line
    dated_line = _names(text, 'dated')
    assert f'[last:{chicago}]' in dated_line
    assert f'[last:{utc_day}]' not in dated_line
    assert f'[last:{older_chicago}]' not in dated_line
    extra_line = _names(text, 'dated-extra')
    assert f'[last:{older_chicago}]' in extra_line
    assert f'[last:{chicago}]' not in extra_line
    assert '[last:' not in _names(text, 'zero')
    assert '[last:' not in _names(text, 'missing')
    assert '1969-12-31' not in text
    foo_line = _names(text, 'foo')
    assert '[ACTIVE:working]' in foo_line
    assert '[ACTIVE:waiting]' not in foo_line
    bar_line = _names(text, 'foo-bar')
    assert '[ACTIVE:waiting]' in bar_line
    assert '[ACTIVE:working]' not in bar_line
    gamma_line = _names(text, 'gamma')
    assert '[ACTIVE:' not in gamma_line
    badts_line = _names(text, 'badts')
    assert '[ACTIVE:working]' in badts_line
    assert '[ACTIVE:waiting]' not in badts_line
    assert all(name != 'linkgit' for name, _argv in calls)
    dirty_calls = [argv for name, argv in calls if name == 'dirty']
    assert dirty_calls
    assert dirty_calls[0][0] == 'git'
    assert '--no-optional-locks' in dirty_calls[0]
    assert 'rev-parse' in dirty_calls[0]
    assert '-C' in dirty_calls[0]


def test_git_nonzero_branch_stdout_is_not_timeout(tmp_path):
    projects = tmp_path / 'projects'
    projects.mkdir()
    repo = projects / 'alpha'
    repo.mkdir()
    (repo / '.git').mkdir()

    def run_git(argv, cwd, timeout):
        if 'rev-parse' in argv:
            return _cp(b'main\n', rc=1, argv=argv)
        return _cp(b'', rc=128, argv=argv)

    text = _render(projects, run_git=run_git)
    line = _names(text, 'alpha')
    assert '[git:main]' in line
    assert '[git:timeout]' not in line


def test_git_timeout_skips_status(tmp_path):
    projects = tmp_path / 'projects'
    projects.mkdir()
    repo = projects / 'alpha'
    repo.mkdir()
    (repo / '.git').mkdir()
    calls = []

    def run_git(argv, cwd, timeout):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, timeout)

    text = _render(projects, run_git=run_git)
    line = _names(text, 'alpha')
    assert '[git:timeout]' in line
    assert '[git:]' not in line
    assert len(calls) == 1
    assert 'status' not in calls[0]

    calls.clear()

    def run_oserror(argv, cwd, timeout):
        calls.append(argv)
        raise OSError('git missing')

    text = _render(projects, run_git=run_oserror)
    line = _names(text, 'alpha')
    assert '[git:timeout]' in line
    assert '[git:]' not in line
    assert len(calls) == 1

    calls.clear()

    def run_status_timeout(argv, cwd, timeout):
        calls.append(argv)
        if 'rev-parse' in argv:
            return _cp(b'main\n', argv=argv)
        raise subprocess.TimeoutExpired(argv, timeout)

    text = _render(projects, run_git=run_status_timeout)
    line = _names(text, 'alpha')
    assert '[git:timeout]' in line
    assert '[git:main]' not in line
    assert len(calls) == 2


def test_git_budget_and_timeout_cost(tmp_path, monkeypatch):
    monkeypatch.setattr(paa_snapshot, 'GIT_CALL_TIMEOUT_SEC', 1.5)
    monkeypatch.setattr(paa_snapshot, 'GIT_BUDGET_SEC', 3.0)
    projects = tmp_path / 'projects'
    projects.mkdir()
    for name in ('a', 'b', 'c'):
        repo = projects / name
        repo.mkdir()
        (repo / '.git').mkdir()
    clock = {'now': 0.0}
    calls = []

    def monotonic():
        return clock['now']

    def run_git(argv, cwd, timeout):
        name = os.path.basename(cwd)
        cmd = 'status' if 'status' in argv else 'rev-parse'
        calls.append((name, cmd, timeout))
        if name == 'a':
            assert timeout == 1.5
            clock['now'] += timeout
            raise subprocess.TimeoutExpired(argv, timeout)
        if name == 'b' and cmd == 'status':
            clock['now'] = 3.0
            return _cp(b'', argv=argv)
        if cmd == 'rev-parse':
            return _cp(b'main\n', argv=argv)
        return _cp(b'', argv=argv)

    text = _render(projects, run_git=run_git, monotonic=monotonic)
    assert [c for c in calls if c[0] == 'a'] == [('a', 'rev-parse', 1.5)]
    assert [c[1] for c in calls if c[0] == 'b'] == ['rev-parse', 'status']
    assert [c for c in calls if c[0] == 'c'] == []
    assert '[git:timeout]' in _names(text, 'a')
    assert '[git:]' not in _names(text, 'a')
    assert '[git:main]' in _names(text, 'b')
    assert '[git:budget]' in _names(text, 'c')
    assert '[git:main]' not in _names(text, 'c')


def test_atomic_write_replaces_without_truncating(tmp_path, monkeypatch):
    projects = tmp_path / 'projects'
    system = projects / '.project-admin-agent' / '.system'
    system.mkdir(parents=True)
    (projects / 'alpha').mkdir()
    dest = system / 'project-snapshot.md'
    old = b'OLD-SNAPSHOT\n'
    dest.write_bytes(old)
    paa_ino = (projects / '.project-admin-agent').stat().st_ino
    before = sorted(os.listdir(projects))
    seen = {}
    mkstemp_dirs = []
    real_replace = os.replace
    real_mkstemp = paa_snapshot.tempfile.mkstemp
    real_open = builtins.open

    def spy_replace(src, dst):
        if os.path.abspath(dst) == str(dest):
            with real_open(dst, 'rb') as handle:
                seen['during'] = handle.read()
        return real_replace(src, dst)

    def spy_mkstemp(*args, **kwargs):
        mkstemp_dirs.append(kwargs.get('dir'))
        return real_mkstemp(*args, **kwargs)

    write_modes = []

    def spy_open(file, mode='r', *args, **kwargs):
        try:
            path = os.path.abspath(os.fspath(file))
        except TypeError:
            path = None
        if path == str(dest) and isinstance(mode, str):
            if any(flag in mode for flag in ('w', 'a', 'x', '+')):
                write_modes.append(mode)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(paa_snapshot.os, 'replace', spy_replace)
    monkeypatch.setattr(paa_snapshot.tempfile, 'mkstemp', spy_mkstemp)
    monkeypatch.setattr(builtins, 'open', spy_open)
    paa_snapshot.write_snapshot(
        str(projects), str(dest),
        history_path=str(tmp_path / 'none.jsonl'),
        status_dir=str(tmp_path / 'no-status'),
        run_git=lambda argv, cwd, timeout: _cp(),
    )
    assert seen['during'] == old
    assert write_modes == []
    assert dest.read_bytes() != old
    assert b'# Project Snapshot' in dest.read_bytes()
    assert b'alpha' in dest.read_bytes()
    assert sorted(os.listdir(projects)) == before
    assert (projects / '.project-admin-agent').stat().st_ino == paa_ino
    assert mkstemp_dirs
    assert os.path.abspath(mkstemp_dirs[0]) == str(system)

    dest.write_bytes(old)
    before_system = set(os.listdir(system))

    def boom_replace(src, dst):
        raise OSError('replace failed')

    monkeypatch.setattr(paa_snapshot.os, 'replace', boom_replace)
    with pytest.raises(OSError, match='replace failed'):
        paa_snapshot.write_snapshot(
            str(projects), str(dest),
            history_path=str(tmp_path / 'none.jsonl'),
            status_dir=str(tmp_path / 'no-status'),
            run_git=lambda argv, cwd, timeout: _cp(),
        )
    assert dest.read_bytes() == old
    assert set(os.listdir(system)) == before_system

    def boom_render(*args, **kwargs):
        raise RuntimeError('render failed')

    monkeypatch.setattr(paa_snapshot, 'render_snapshot', boom_render)
    with pytest.raises(RuntimeError, match='render failed'):
        paa_snapshot.write_snapshot(
            str(projects), str(dest),
            history_path=str(tmp_path / 'none.jsonl'),
        )
    assert dest.read_bytes() == old
    assert set(os.listdir(system)) == before_system

    bare = tmp_path / 'bare'
    bare.mkdir()
    missing_dest = bare / '.project-admin-agent' / '.system' / 'project-snapshot.md'
    paa_snapshot.write_snapshot(
        str(bare), str(missing_dest),
        history_path=str(tmp_path / 'none.jsonl'),
        status_dir=str(tmp_path / 'no-status'),
    )
    assert list(bare.iterdir()) == []


def test_explicit_dest_parent_may_be_created(tmp_path):
    projects = tmp_path / 'projects'
    projects.mkdir()
    (projects / 'alpha').mkdir()
    dest = tmp_path / 'out' / 'project-snapshot.md'
    paa_snapshot.write_snapshot(
        str(projects), str(dest),
        history_path=str(tmp_path / 'none.jsonl'),
        status_dir=str(tmp_path / 'no-status'),
        run_git=lambda argv, cwd, timeout: _cp(),
    )
    assert dest.is_file()
    assert b'alpha' in dest.read_bytes()
    assert sorted(os.listdir(projects)) == ['alpha']


def test_refresh_paa_snapshot_does_not_wait(tmp_path):
    projects = tmp_path / 'projects'
    (projects / '.project-admin-agent').mkdir(parents=True)
    (projects / 'alpha' / '.git').mkdir(parents=True)
    release = threading.Event()
    entered = threading.Event()
    done = threading.Event()
    box = {}

    def run_git(argv, cwd, timeout):
        entered.set()
        release.wait()
        return _cp(b'main\n', argv=argv)

    sched = paa_snapshot.SnapshotScheduler()

    def _call():
        try:
            paa_snapshot.refresh_paa_snapshot(
                str(projects),
                scheduler=sched,
                run_git=run_git,
                history_path=str(tmp_path / 'history.jsonl'),
                status_dir=str(tmp_path / 'status'),
            )
        except Exception as exc:
            box['exc'] = exc
        finally:
            done.set()

    threading.Thread(target=_call, daemon=True).start()
    assert done.wait(timeout=5), 'refresh_paa_snapshot blocked'
    assert 'exc' not in box
    assert not release.is_set()
    assert entered.wait(timeout=5)
    release.set()
    sched.join(timeout=5)
    assert sched._thread is not None
    assert not sched._thread.is_alive()
    snap = projects / '.project-admin-agent' / '.system' / 'project-snapshot.md'
    assert snap.is_file()
    assert 'alpha' in snap.read_text()


def test_scheduler_coalesces_to_one_worker(tmp_path, monkeypatch):
    projects = tmp_path / 'projects'
    (projects / '.project-admin-agent').mkdir(parents=True)
    depth = {'cur': 0, 'max': 0}
    count = {'n': 0}
    entered = threading.Event()
    release = threading.Event()

    def fake_write(projects_dir, dest, **kwargs):
        depth['cur'] += 1
        depth['max'] = max(depth['max'], depth['cur'])
        count['n'] += 1
        try:
            if count['n'] == 1:
                entered.set()
                release.wait()
        finally:
            depth['cur'] -= 1

    monkeypatch.setattr(paa_snapshot, 'write_snapshot', fake_write)
    sched = paa_snapshot.SnapshotScheduler()
    try:
        paa_snapshot.refresh_paa_snapshot(
            str(projects),
            scheduler=sched,
            history_path=str(tmp_path / 'history.jsonl'),
            status_dir=str(tmp_path / 'status'),
        )
        assert entered.wait(timeout=5)
        paa_snapshot.refresh_paa_snapshot(
            str(projects),
            scheduler=sched,
            history_path=str(tmp_path / 'history.jsonl'),
            status_dir=str(tmp_path / 'status'),
        )
        assert depth['max'] == 1
    finally:
        release.set()
    sched.join(timeout=5)
    assert count['n'] == 2
    assert depth['max'] == 1


def test_logger_exception_does_not_stick_running(tmp_path, monkeypatch):
    projects = tmp_path / 'projects'
    projects.mkdir()
    dest = tmp_path / 'snap.md'
    state = {'writes': 0, 'fail': True}

    def fake_write(projects_dir, dest_path, **kwargs):
        state['writes'] += 1
        if state['fail']:
            raise RuntimeError('disk')

    def bad_logger(exc):
        raise RuntimeError('log sink')

    monkeypatch.setattr(paa_snapshot, 'write_snapshot', fake_write)
    sched = paa_snapshot.SnapshotScheduler(logger=bad_logger)
    sched.schedule(str(projects), str(dest))
    sched.join(timeout=5)
    assert state['writes'] == 1
    assert sched._running is False
    state['fail'] = False
    sched.schedule(str(projects), str(dest))
    sched.join(timeout=5)
    assert state['writes'] == 2
    assert sched._running is False
    assert sched._thread is not None
    assert not sched._thread.is_alive()


def test_refresh_missing_paa_dir_does_not_create_or_thread(tmp_path, monkeypatch):
    projects = tmp_path / 'projects'
    projects.mkdir()
    (projects / 'alpha').mkdir()
    (projects / 'notes.txt').write_text('x\n')
    before = sorted(os.listdir(projects))
    writes = {'n': 0}

    def fake_write(*args, **kwargs):
        writes['n'] += 1

    monkeypatch.setattr(paa_snapshot, 'write_snapshot', fake_write)
    sched = paa_snapshot.SnapshotScheduler()
    paa_snapshot.refresh_paa_snapshot(
        str(projects),
        scheduler=sched,
        run_git=lambda argv, cwd, timeout: (_ for _ in ()).throw(
            AssertionError('git should not run')),
    )
    sched.join(timeout=2)
    assert writes['n'] == 0
    assert sched._thread is None
    assert sched._running is False
    assert not (projects / '.project-admin-agent').exists()
    assert sorted(os.listdir(projects)) == before


def test_deploy_copies_snapshot_without_subprocess(tmp_path):
    src = tmp_path / 'pkg'
    src.mkdir()
    for name in (
        'AGENTS.md', 'AGENTS-SUPPLEMENT.md', 'gather-context.sh', 'settings.json',
    ):
        (src / name).write_bytes((_PKG / name).read_bytes())
    assert not (src / 'paa_snapshot.py').exists()
    projects = tmp_path / 'projects'
    projects.mkdir()
    (projects / 'alpha').mkdir()
    (projects / 'beta').mkdir()

    def boom(*args, **kwargs):
        raise AssertionError(f'subprocess used: {args} {kwargs}')

    with patch('subprocess.run', boom), patch('subprocess.Popen', boom):
        paa_dir = Path(deploy_paa_harness(str(src), str(projects)))

    assert (paa_dir / 'AGENTS.md').is_file()
    script = paa_dir / '.system' / 'gather-context.sh'
    assert script.is_file()
    assert os.access(script, os.X_OK)
    script_text = script.read_text()
    assert 'exec python3' in script_text
    assert 'paa_snapshot.py' in script_text
    copied = paa_dir / '.system' / 'paa_snapshot.py'
    assert copied.is_file()
    assert copied.read_bytes() == (_ROOT / 'paa_snapshot.py').read_bytes()
    assert copied.stat().st_mode & 0o777 == 0o644

    result = subprocess.run(
        [str(script)],
        cwd=str(script.parent),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    snapshot = (script.parent / 'project-snapshot.md').read_text()
    assert 'alpha' in snapshot
    assert 'beta' in snapshot
    assert 'Active: 2' in snapshot


def test_repo_main_refuses(tmp_path):
    script = _ROOT / 'paa_snapshot.py'
    watched = [
        _ROOT / 'project-snapshot.md',
        Path.home() / '.ProjectMan' / 'project-snapshot.md',
        Path.home() / '.ProjectMan' / '.project-admin-agent'
        / '.system' / 'project-snapshot.md',
    ]
    before = {
        path: path.stat().st_mtime_ns if path.exists() else None
        for path in watched
    }
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2, result.stderr
    after = {
        path: path.stat().st_mtime_ns if path.exists() else None
        for path in watched
    }
    assert after == before


def _method_body(src, name):
    lines = src.splitlines(keepends=True)
    start = None
    indent = None
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(f'def {name}('):
            start = i
            indent = len(line) - len(stripped)
            break
    if start is None:
        raise AssertionError(f'missing {name}')
    end = len(lines)
    for j in range(start + 1, len(lines)):
        line = lines[j]
        if not line.strip():
            continue
        ind = len(line) - len(line.lstrip())
        if ind <= indent and line.lstrip().startswith('def '):
            end = j
            break
    return ''.join(lines[start:end])


def test_source_wiring_snapshot_after_fork():
    card = (_ROOT / 'paa_card_window.py').read_text()
    body = _method_body(card, '_spawn_chat')
    spawn_at = body.find('_spawn_vte_child(')
    refresh_at = body.find('refresh_paa_snapshot')
    assert spawn_at != -1
    assert refresh_at != -1
    assert refresh_at > spawn_at
    for banned in ('write_snapshot', '.join(', 'subprocess', 'gather-context'):
        assert banned not in body

    main_body = _method_body((_ROOT / 'main.py').read_text(), '_refresh_paa_snapshot')
    assert 'Popen' not in main_body
    assert 'subprocess.run' not in main_body

    deploy = (_ROOT / 'paa_deploy.py').read_text()
    assert 'subprocess.run' not in deploy
    assert 'Popen' not in deploy


def test_paa_snapshot_stdlib_imports_only():
    src = (_ROOT / 'paa_snapshot.py').read_text()
    for name in ('gi', 'model', 'paa_deploy', 'debug_log'):
        assert f'import {name}' not in src
        assert f'from {name}' not in src


def test_default_run_git_kills_process_group(monkeypatch):
    seen = {}

    def fake_run(*args, **kwargs):
        seen['args'] = args
        seen['kwargs'] = kwargs
        exc = subprocess.TimeoutExpired(args[0], kwargs.get('timeout'))
        exc.pid = 4321
        raise exc

    killed = {}

    def fake_killpg(pid, sig):
        killed['pid'] = pid
        killed['sig'] = sig

    waited = {}

    def fake_waitpid(pid, flags):
        waited['pid'] = pid
        waited['flags'] = flags
        return (pid, 0)

    monkeypatch.setattr(paa_snapshot.subprocess, 'run', fake_run)
    monkeypatch.setattr(paa_snapshot.os, 'killpg', fake_killpg)
    monkeypatch.setattr(paa_snapshot.os, 'waitpid', fake_waitpid)
    with pytest.raises(subprocess.TimeoutExpired):
        paa_snapshot.default_run_git(['git', 'status'], '/tmp/repo', 0.2)
    kw = seen['kwargs']
    assert kw['cwd'] == '/tmp/repo'
    assert kw['timeout'] == 0.2
    assert kw['start_new_session'] is True
    assert kw['stdin'] is subprocess.DEVNULL
    assert kw['stdout'] is subprocess.PIPE
    assert kw['stderr'] is subprocess.DEVNULL
    assert killed == {'pid': 4321, 'sig': signal.SIGKILL}
    assert waited == {'pid': 4321, 'flags': 0}

    def explode_killpg(pid, sig):
        raise ProcessLookupError

    def explode_waitpid(pid, flags):
        raise ChildProcessError

    monkeypatch.setattr(paa_snapshot.os, 'killpg', explode_killpg)
    monkeypatch.setattr(paa_snapshot.os, 'waitpid', explode_waitpid)
    with pytest.raises(subprocess.TimeoutExpired):
        paa_snapshot.default_run_git(['git', 'status'], '/tmp/repo', 0.2)
