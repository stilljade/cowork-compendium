from __future__ import annotations

import ast
import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from . import browser_policy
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
    from . import auto_route, budget, contract, sessions
    from .annotation_guard import _linked

    brief = ROOT / 'tasks' / task / 'brief.md'
    card = contract.read(brief.parent)
    if _linked(brief) or brief.is_symlink():
        raise ValueError('linked project brief')
    if not card and not brief.is_file():
        if external:
            raise ValueError('external delivery requires the registered task brief')
        return ROOT
    text = '' if card else brief.read_text(encoding='utf-8')
    route = card['route'] if card else auto_route.parse_route(text)
    if card and card['task_kind'] not in ('code', 'script'):
        raise ValueError('contract.json task kind mismatch')
    registered = sessions.list_task_sessions(task_id=task, read_only=True)
    if not external:
        scopes = [r.get('project_root') for r in registered if r.get('mode') == 'workspace-write']
        defaults = [r for r in registered if _default_channel(r, _DEFAULT_WRITERS)]
        if card:
            scopes.append(card['cwd'])
        if defaults:
            roles = card['roles'] if card else auto_route.parse_brief_header(text)[1]
            scopes.extend(r.get('project_root') for r in defaults if r['worker_member'] == roles['author'])
        if route is not None:
            scopes.append(route.get('cwd'))
        if any(not cwd or not Path(cwd).resolve().is_relative_to(ROOT) for cwd in scopes):
            raise ValueError('external task cannot deliver hub files')
        return ROOT
    kind, roles = (card['task_kind'], card['roles']) if card else auto_route.parse_brief_header(text)
    rows = [a for a in budget.ledger_snapshot(task_id=task, read_only=True)['attempts']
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
    if len(roots) != 1 or (card and card['cwd'] not in roots) or (route is not None and route.get('cwd') not in roots):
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


def _snapshot(groups, *, preflight=False):
    from .annotation_guard import check_files

    workspace = None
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
        if workspace is not None and workspace != root:
            raise ValueError('cannot mix workspaces in one verification run')
        workspace = root
        bindings.append(dict(task_id=task, attempt_id=attempt, files=_files(paths, root)))
    if not bindings:
        raise ValueError('missing --bind TASK_ID ATTEMPT_ID')
    if preflight:
        check_files('code', [workspace / name for row in bindings for name in row['files']], ())
    current = fingerprint() if workspace == ROOT else fingerprint(workspace)
    if workspace != ROOT:
        project = dict(root_sha256=hashlib.sha256(os.fsencode(workspace)).hexdigest(), fingerprint=current)
        for row in bindings:
            row['project'] = project
    return workspace, bindings, current


def _bindings(groups) -> list[dict[str, Any]]:
    return _snapshot(groups)[1]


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


_UNITTEST = """
import json
import sys
import unittest
from pathlib import Path

__package__ = 'unittest'

class Loader(unittest.TestLoader):
    def _match_path(self, path, full_path, pattern):
        return (path.startswith('test_') and path.endswith('.py')) or path.endswith('_test.py')

suite = unittest.TestSuite()
for name in sys.argv[1:-1]:
    folder = Path(name)
    top = folder.parent if (folder / '__init__.py').is_file() else folder
    suite.addTests(Loader().discover(str(folder), top_level_dir=str(top)))
result = unittest.TextTestRunner(verbosity=2).run(suite)
Path(sys.argv[-1]).write_text(json.dumps(dict(
    ran=result.testsRun, failures=len(result.failures), errors=len(result.errors),
    skipped=len(result.skipped), unexpected_successes=len(result.unexpectedSuccesses))))
sys.exit(not result.wasSuccessful())
"""


def _pytest_style(path: Path, configured: bool) -> bool:
    try:
        tree = ast.parse(path.read_bytes(), filename=str(path))
    except SyntaxError as exc:
        raise ValueError(f'invalid Python test {path}: {exc}') from exc
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith('test'):
            return True
        if isinstance(node, ast.ClassDef) and node.name.startswith('Test'):
            if not node.bases or configured and not any(ast.unparse(base).endswith('TestCase') for base in node.bases):
                return True
        if isinstance(node, ast.ImportFrom) and node.module == 'pytest':
            return True
        if isinstance(node, ast.Import) and any(alias.name == 'pytest' for alias in node.names):
            return True
    return False


def _verifiers(root: Path):
    folders = []
    tests = []
    for name in ('tests', 'test'):
        folder = root / name
        if folder.is_symlink():
            raise ValueError('linked external test directory')
        files = sorted({path for pattern in ('test_*.py', '*_test.py') for path in folder.rglob(pattern)
                        if path.is_file()})
        if files:
            if any(path.is_symlink() for path in files):
                raise ValueError('linked external test file')
            folders.append(name)
            tests.extend(files)
    if tests:
        configured = (any((root / name).is_file() for name in ('pytest.ini', '.pytest.ini', 'pytest.toml', 'conftest.py'))
                      or any(path.is_file() and b'pytest' in path.read_bytes()
                             for path in (root / 'pyproject.toml', root / 'setup.cfg', root / 'tox.ini',
                                          *root.glob('requirements*.txt'))))
        if any(_pytest_style(path, configured) for path in tests):
            yield 'pytest', [sys.executable, '-B', '-m', 'pytest', '-p', 'no:cacheprovider', *folders]
        else:
            starts = set()
            for test in tests:
                start = test.parent
                while start.parent != root and (start / '__init__.py').is_file():
                    start = start.parent
                starts.add(str(start.relative_to(root)))
            yield 'unittest', [sys.executable, '-B', '-c', _UNITTEST, *sorted(starts)]
    package = root / 'package.json'
    if package.is_file():
        data = json.loads(package.read_text(encoding='utf-8-sig'))
        scripts = data.get('scripts') if isinstance(data, dict) else None
        test = scripts.get('test') if isinstance(scripts, dict) else None
        if isinstance(test, str) and test.strip() and not re.search(r'no\s+test\s+specified', test, re.I):
            yield 'npm', ['npm', 'test']
    if (root / 'go.mod').is_file():
        yield 'go', ['go', 'test', './...']
    if (root / 'Cargo.toml').is_file():
        yield 'cargo', ['cargo', 'test']


def _run_verifier(root: Path, runner: str, command: list[str]) -> dict[str, Any]:
    env = os.environ.copy()
    for key in ('COWORK_ACTIVE_PM', 'PYTHONPATH', 'PYTEST_ADDOPTS', 'PYTEST_PLUGINS'):
        env.pop(key, None)
    with tempfile.TemporaryDirectory() as temp:
        output = Path(temp) / 'results'
        if runner in ('pytest', 'unittest'):
            env['PYTHONPATH'] = os.pathsep.join((str(root / 'src'), str(root)))
            if runner == 'pytest':
                command = [*command, '--junitxml', str(output)]
            else:
                command = [*command, str(output)]
        try:
            result = subprocess.run(browser_policy.seatbelt(command), cwd=str(root), env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, errors='replace')
        except OSError as exc:
            raise ValueError(f'external {runner} verifier unavailable: {exc}') from exc
        stats = dict(runner=runner, returncode=result.returncode, output=result.stdout, stderr=result.stderr)
        if runner in ('pytest', 'unittest'):
            if not output.is_file() or output.is_symlink():
                raise ValueError(f'external {runner} verifier produced no results: {result.stderr}')
            if runner == 'unittest':
                counts = json.loads(output.read_text())
                if not isinstance(counts, dict) or set(counts) != {'ran', 'skipped', 'failures', 'errors', 'unexpected_successes'}:
                    raise ValueError('invalid external unittest results')
                stats.update(counts)
            else:
                try:
                    suite, = ET.parse(output).getroot().findall('testsuite')
                    stats.update(ran=int(suite.attrib['tests']), unexpected_successes=0,
                                 **{k: int(suite.attrib[k]) for k in ('failures', 'errors', 'skipped')})
                except (ET.ParseError, KeyError, ValueError) as exc:
                    raise ValueError('invalid external pytest results') from exc
        return stats


def _tests_ok(tests, external):
    if not isinstance(tests, dict) or type(tests.get('returncode')) is not int or tests['returncode'] != 0:
        return False
    runner = tests.get('runner')
    if external and runner in ('npm', 'go', 'cargo'):
        return True
    return ((runner == 'unittest' or external and runner == 'pytest')
            and type(tests.get('ran')) is int and tests['ran'] > 0
            and all(type(tests.get(k)) is int and tests[k] == 0
                    for k in ('skipped', 'failures', 'errors', 'unexpected_successes')))


def _external_syntax(root, bindings):
    sources = {root / name for binding in bindings for name in binding['files'] if name.lower().endswith('.py')}
    for path in sources:
        try:
            ast.parse(path.read_bytes(), filename=str(path))
        except SyntaxError as exc:
            raise ValueError(f'invalid Python delivery {path}: {exc}') from exc
    return dict(ok=True, checked=len(sources), errors=[])


def _verifier_digest(root: Path) -> str:
    files = {root / name for name in (
        'pytest.ini', '.pytest.ini', 'pytest.toml', 'conftest.py', 'pyproject.toml',
        'setup.cfg', 'tox.ini', 'package.json', 'Cargo.toml', 'go.mod',
    )}
    files.update(root.glob('requirements*.txt'))
    for folder in ('tests', 'test'):
        if (root / folder).is_symlink():
            raise ValueError('linked external test directory')
        files.update((root / folder).rglob('*.py'))
    if any(path.is_symlink() for path in files):
        raise ValueError('linked external verifier file')
    hashes = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in files if p.is_file()}
    return hashlib.sha256(_encode(hashes)).hexdigest()


def _external_check(root, bindings):
    started = time.perf_counter()
    syntax = _external_syntax(root, bindings)
    commands = list(_verifiers(root))
    if not commands:
        raise ValueError('external project has no runnable test verifier')
    results = [_run_verifier(root, runner, command) for runner, command in commands]
    return dict(ok=all(_tests_ok(row, True) for row in results), tests=results[0], additional_tests=results[1:],
                syntax=syntax,
                duration_ms=round((time.perf_counter() - started) * 1000, 1))


def _passed(report: dict[str, Any], *, external=False) -> None:
    if (report.get('ok') is not True or 'behavior' in report or not _tests_ok(report.get('tests'), external)
            or not all(_tests_ok(row, external) for row in report.get('additional_tests', []))
            or report.get('syntax', {}).get('ok') is not True):
        raise ValueError('successful runner tests with zero skips and failures required')


def _authenticated(run_id: str, key: bytes) -> bytes:
    encoded = _read(_STORE / (run_id + '.json'))
    digest = hashlib.sha256(encoded).digest()
    expected = digest + hmac.digest(key, run_id.encode('ascii') + digest, 'sha256')
    if not hmac.compare_digest(_read(_STORE / (run_id + '.record')), expected):
        raise ValueError('runner report mismatch')
    return encoded


def _reusable(root, before, verifier_digest):
    if os.environ.get('COWORK_NO_VERIFY_REUSE') == '1':
        return None
    try:
        _private_store(False)
        key = _key(False)
    except FileNotFoundError:
        return None
    candidates = []
    for path in _STORE.glob('*.json'):
        if re.fullmatch(r'[0-9a-f]{64}', path.stem):
            try:
                candidates.append((path.lstat().st_mtime_ns, path.stem))
            except OSError:
                continue
    for _, run_id in sorted(candidates, reverse=True):
        try:
            encoded = _authenticated(run_id, key)
            existing = json.loads(encoded)
            if (existing['run_id'] != run_id or existing.get('reused') or encoded != _encode(existing)
                    or not 0 <= time.time() - existing['issued_at'] < _TTL
                    or existing['workspace'] != str(root) or existing['workspace_fingerprint'] != before
                    or existing.get('verifier_digest') != verifier_digest):
                continue
            _passed(existing, external=root != ROOT)
            if any(_files([root / name for name in row['files']], root) != row['files']
                   for row in existing['bindings']):
                continue
            return dict(existing, reused=True, reused_from_run_id=run_id)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return None


def run(groups, *, workers=None) -> dict[str, Any]:
    from . import cli

    groups = list(groups)
    root, bindings, before = _snapshot(groups, preflight=True)
    external = root != ROOT
    if not external and cli.ROOT != ROOT:
        raise ValueError('runner workspace mismatch')
    verifier_digest = _verifier_digest(root) if external else None
    report = _reusable(root, before, verifier_digest)
    if report is None:
        report = _external_check(root, bindings) if external else (cli.check() if workers is None else cli.check(workers))
    elif external:
        _external_syntax(root, bindings)
    if not report['ok']:
        return report
    _passed(report, external=external)
    if ((external and verifier_digest != _verifier_digest(root))
            or (root, bindings, before) != _snapshot(groups)
            or not external and before != report.get('workspace_fingerprint')):
        raise ValueError('workspace or delivery files changed during check')
    if external:
        report['verifier_digest'] = verifier_digest
    report['workspace_fingerprint'] = before
    _private_store(True)
    run_id = secrets.token_hex(32)
    receipt = _STORE / (run_id + '.json')
    issued_at = report["issued_at"] if report.get("reused") else int(time.time())
    report.update(run_id=run_id, issued_at=issued_at, workspace=str(root),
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
    if _authenticated(run_id, _key(False)) != _encode(report):
        raise ValueError('runner report mismatch')
    if not 0 <= time.time() - report['issued_at'] < _TTL:
        raise ValueError('runner report expired or dated in the future')
    folder = Path(task_dir)
    if (not task_id or not attempt_id or folder.is_symlink() or _linked(folder)
            or folder.resolve(strict=True).name != task_id):
        raise ValueError('matching task directory, --task-id and --attempt-id required')
    root, bindings, current = _snapshot([((task_id, attempt_id), files)])
    _passed(report, external=root != ROOT)
    binding = bindings[0]
    if 'project' in binding and folder.resolve() != ROOT / 'tasks' / task_id:
        raise ValueError('external delivery task directory mismatch')
    if binding not in report['bindings']:
        raise ValueError('task, attempt or delivery files mismatch')
    if root != ROOT and report.get('verifier_digest') != _verifier_digest(root):
        raise ValueError('external verifier mismatch')
    if report['workspace'] != str(root) or report['workspace_fingerprint'] != current:
        raise ValueError('workspace fingerprint mismatch')
