from __future__ import annotations

import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import ROOT

_TTL = 3600
_STORE = Path(pwd.getpwuid(os.getuid()).pw_dir) / '.cowork-verification-v1'
_DEFAULT_WRITERS = ('claude', 'gemini_pi')
_DEFAULT_REVIEWERS = ('claude', 'aws_quick')


def _encode(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def _private_store(create: bool) -> None:
    if _STORE.resolve() != _STORE or _STORE.is_relative_to(ROOT):
        raise ValueError('unsafe runner store location')
    if create:
        _STORE.mkdir(mode=0o700, exist_ok=True)
    info = _STORE.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('unsafe runner store permissions')


def _save(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'wb') as handle:
        handle.write(data)


def _read(path: Path) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise ValueError('unsafe runner record')
        return handle.read()


def _key(create: bool) -> bytes:
    path = _STORE / 'runner.key'
    if create:
        try:
            _save(path, secrets.token_bytes(32))
        except FileExistsError:
            pass
    key = _read(path)
    if len(key) != 32:
        raise ValueError('invalid runner key')
    return key


def _default_channel(session, members):
    return (session.get('mode') == 'default' and session.get('worker') in members
            and session.get('worker') == session.get('worker_member'))


def _project(task, attempt, external):
    from . import auto_route, budget, sessions
    from .annotation_guard import _linked

    brief = ROOT / 'tasks' / task / 'brief.md'
    if _linked(brief) or brief.is_symlink():
        raise ValueError('linked project brief')
    if not brief.is_file():
        if external:
            raise ValueError('external delivery requires the registered task brief')
        return ROOT
    text = brief.read_text(encoding='utf-8')
    route = auto_route.parse_route(text)
    registered = sessions.list_task_sessions(task_id=task)
    if not external:
        scopes = [r.get('project_root') for r in registered if r.get('mode') == 'workspace-write']
        defaults = [r for r in registered if _default_channel(r, _DEFAULT_WRITERS)]
        if defaults:
            _, roles = auto_route.parse_brief_header(text)
            scopes.extend(r.get('project_root') for r in defaults if r['worker_member'] == roles['author'])
        if route is not None:
            scopes.append(route.get('cwd'))
        if any(not cwd or not Path(cwd).resolve().is_relative_to(ROOT) for cwd in scopes):
            raise ValueError('external task cannot deliver hub files')
        return ROOT
    kind, roles = auto_route.parse_brief_header(text)
    rows = [a for a in budget.ledger_snapshot(task_id=task)['attempts']
            if a.get('attempt_id') == attempt and a.get('task_id') == task and a.get('task_kind') == kind
            and a.get('member') == roles['author'] and a.get('outcome') == 'ok'
            and not a.get('cached') and budget.infer_attempt_role(a) == 'author']
    if kind not in ('code', 'script') or len(rows) != 1:
        raise ValueError('external delivery requires a completed author attempt')
    worker = rows[0]['worker']
    if worker == 'current_session':
        auto_route._validate_route_record(route)
        if (route['channel'], route['author'], route['reviewer'], route['task_kind']) != (
                worker, roles['author'], roles['reviewer'], kind):
            raise ValueError('external delivery route mismatch')
    roots = set()
    for session in registered:
        if worker == 'current_session':
            if session.get('worker_member') != roles['reviewer']:
                continue
            if session.get('mode') != 'read-only' and not _default_channel(session, _DEFAULT_REVIEWERS):
                continue
        else:
            if session.get('worker') != worker or session.get('worker_member') != roles['author']:
                continue
            if session.get('mode') != 'workspace-write' and not _default_channel(session, _DEFAULT_WRITERS):
                continue
        root = session.get('project_root')
        if root and root == session.get('initial_cwd') == session.get('cwd'):
            roots.add(root)
    if len(roots) != 1 or (route is not None and route.get('cwd') not in roots):
        raise ValueError('external delivery requires one matching registered project')
    root = Path(roots.pop())
    if (not root.is_absolute() or root.resolve(strict=True) != root or root.is_relative_to(ROOT)
            or ROOT.is_relative_to(root) or (root / '.git').is_symlink() or not (root / '.git').is_dir()):
        raise ValueError('invalid external Git project')
    return root


def _project_files(root, paths):
    env = dict(PATH=os.defpath, LC_ALL='C', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0')
    result = subprocess.run(['git', '-C', str(root), '-c', 'core.fsmonitor=false',
                             '-c', 'core.hooksPath=' + os.devnull, '--literal-pathspecs', 'ls-files',
                             '--cached', '--others', '--exclude-standard', '-z', '--', *paths],
                            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode or set(result.stdout.split(b'\0')) - {b''} != {os.fsencode(p) for p in paths}:
        raise ValueError('external delivery requires visible Git project files')


def _files(paths, root) -> dict[str, str]:
    from .annotation_guard import _linked

    if isinstance(paths, (str, Path)):
        paths = [paths]
    if not paths:
        raise ValueError('each --bind requires --delivery-file')
    hashes = {}
    for item in paths:
        path = Path(item)
        if _linked(path) or path.is_symlink() or not path.is_file():
            raise ValueError('delivery requires regular non-symlink files')
        path = path.resolve(strict=True)
        relative = path.relative_to(root)
        if root != ROOT and any((d / ".git").exists() for d in path.parents if d != root and d.is_relative_to(root)):
            raise ValueError("nested project delivery file")
        if relative.parts[0] in ('.git', 'state', 'tasks') or str(relative) in hashes:
            raise ValueError('invalid or duplicate workspace delivery file')
        info = path.stat()
        if not info.st_size or info.st_nlink != 1:
            raise ValueError('empty or linked delivery file')
        hashes[str(relative)] = hashlib.sha256(path.read_bytes()).hexdigest()
    if root != ROOT:
        _project_files(root, hashes)
    return hashes


def _bindings(groups) -> list[dict[str, Any]]:
    bindings = []
    attempts = set()
    for (task, attempt), paths in groups:
        if (not all(isinstance(v, str) and v.strip() == v and v not in ('', '.', '..') and '/' not in v
                    for v in (task, attempt)) or attempt in attempts):
            raise ValueError('invalid or duplicate --bind TASK_ID ATTEMPT_ID')
        attempts.add(attempt)
        if isinstance(paths, (str, Path)):
            paths = [paths]
        remote = any(not Path(p).resolve().is_relative_to(ROOT) for p in paths or ())
        root = _project(task, attempt, remote)
        binding = dict(task_id=task, attempt_id=attempt, files=_files(paths, root))
        if remote:
            binding['project'] = dict(root_sha256=hashlib.sha256(os.fsencode(root)).hexdigest(),
                                      fingerprint=fingerprint(root))
        bindings.append(binding)
    if not bindings:
        raise ValueError('missing --bind TASK_ID ATTEMPT_ID')
    return bindings


def fingerprint(root=None) -> dict[str, Any]:
    from .cli import workspace_fingerprint

    current = workspace_fingerprint() if root is None else workspace_fingerprint(root)
    if (not isinstance(current, dict) or not isinstance(current.get('git_head'), str)
            or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', current['git_head'])
            or not isinstance(current.get('dirty_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', current['dirty_sha256'])
            or type(current.get('dirty_files')) is not int or current['dirty_files'] < 0):
        raise ValueError('missing or invalid workspace fingerprint')
    return current


def _passed(report: dict[str, Any]) -> None:
    tests = report.get('tests')
    if (report.get('ok') is not True or 'behavior' in report or not isinstance(tests, dict)
            or tests.get('runner') != 'unittest' or type(tests.get('ran')) is not int or tests['ran'] <= 0
            or any(type(tests.get(k)) is not int or tests[k] != 0 for k in ('returncode', 'skipped', 'failures', 'errors', 'unexpected_successes'))
            or report.get('syntax', {}).get('ok') is not True):
        raise ValueError('successful runner tests with zero skips and failures required')


def run(groups) -> dict[str, Any]:
    from . import cli

    if cli.ROOT != ROOT:
        raise ValueError('runner workspace mismatch')
    bindings = _bindings(groups)
    before = fingerprint()
    report = cli.check()
    if not report['ok']:
        return report
    _passed(report)
    if before != report.get('workspace_fingerprint') or bindings != _bindings(groups):
        raise ValueError('workspace or delivery files changed during check')
    _private_store(True)
    run_id = secrets.token_hex(32)
    receipt = _STORE / (run_id + '.json')
    report.update(run_id=run_id, issued_at=int(time.time()), workspace=str(ROOT),
                  bindings=bindings, verify_evidence=str(receipt))
    encoded = _encode(report)
    digest = hashlib.sha256(encoded).digest()
    mac = hmac.digest(_key(True), run_id.encode('ascii') + digest, 'sha256')
    _save(receipt, encoded)
    _save(_STORE / (run_id + '.record'), digest + mac)
    return report


def verify(report: dict[str, Any], path: Path, task_dir, task_id, attempt_id, files) -> None:
    from .annotation_guard import _linked

    run_id = report.get('run_id')
    if not isinstance(run_id, str) or not re.fullmatch(r'[0-9a-f]{64}', run_id):
        raise ValueError('trusted check run_id required')
    if _linked(path) or path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError('linked runner report')
    resolved = path.resolve(strict=True)
    if resolved.is_relative_to(ROOT) and not resolved.is_relative_to(ROOT / 'tasks'):
        raise ValueError('keep the runner report outside tested sources')
    _private_store(False)
    receipt = _STORE / (run_id + '.json')
    encoded = _read(receipt)
    digest = hashlib.sha256(encoded).digest()
    expected = digest + hmac.digest(_key(False), run_id.encode('ascii') + digest, 'sha256')
    if not hmac.compare_digest(_read(_STORE / (run_id + '.record')), expected) or encoded != _encode(report):
        raise ValueError('runner report mismatch')
    _passed(report)
    if not 0 <= time.time() - report['issued_at'] < _TTL:
        raise ValueError('runner report expired or dated in the future')
    folder = Path(task_dir)
    if (not task_id or not attempt_id or folder.is_symlink() or _linked(folder)
            or folder.resolve(strict=True).name != task_id):
        raise ValueError('matching task directory, --task-id and --attempt-id required')
    binding = _bindings([((task_id, attempt_id), files)])[0]
    if 'project' in binding and folder.resolve() != ROOT / 'tasks' / task_id:
        raise ValueError('external delivery task directory mismatch')
    if binding not in report['bindings']:
        raise ValueError('task, attempt or delivery files mismatch')
    if report['workspace'] != str(ROOT) or report['workspace_fingerprint'] != fingerprint():
        raise ValueError('workspace fingerprint mismatch')
