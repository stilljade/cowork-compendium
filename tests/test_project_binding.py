import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from cowork import auto_route, budget, cli, sessions, verification


class ProjectBindingTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / 'hub'
        self.project = base / 'project'
        self.project.mkdir()
        env = dict(PATH=os.defpath, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(['git', 'init', '-q', '--template='], cwd=self.project, env=env, check=True)
        self.file = self.project / 'code.ts'
        self.file.write_text('let value = 1;')
        self.folder = self.root / 'tasks' / 'project-check'
        self.folder.mkdir(parents=True)
        self.brief = self.folder / 'brief.md'
        self.header = '# project-check\n\ncode\n\nPM one · 主写 one · 复核 two\n'
        self.brief.write_text(self.header)
        self.enterContext(patch.object(verification, 'ROOT', self.root))
        self.attempt = dict(task_id=self.folder.name, task_kind='code', attempt_id='a', outcome='ok',
                            member='one', worker='one_rw', role='author')
        self.session = dict(worker='one_rw', worker_member='one', mode='workspace-write',
                            initial_cwd=str(self.project), cwd=str(self.project), project_root=str(self.project))
        self.sessions = [self.session]
        self.enterContext(patch.object(sessions, 'list_task_sessions', return_value=self.sessions))
        self.enterContext(patch.object(budget, 'ledger_snapshot', return_value={'attempts': [self.attempt]}))
        self.snapshot = self.enterContext(patch.object(cli, 'workspace_fingerprint', return_value={
            'git_head': 'a' * 40, 'dirty_sha256': 'b' * 64, 'dirty_files': 1}))

    def bind(self, *files, attempt='a'):
        return verification._bindings([((self.folder.name, attempt), list(files or (self.file,)))])[0]

    def test_files_and_checkout_are_both_bound(self):
        original = self.bind()
        self.assertEqual(list(original['files']), ['code.ts'])
        self.snapshot.assert_called_once_with(self.project)
        self.file.write_text('let value = 2;')
        self.assertNotEqual(original['files'], self.bind()['files'])
        self.snapshot.return_value = dict(self.snapshot.return_value, git_head='d' * 40)
        self.assertNotEqual(original['project'], self.bind()['project'])
        self.snapshot.return_value = None
        with self.assertRaises(ValueError):
            self.bind()

    def test_requires_matching_attempt_and_registered_write_scope(self):
        with self.assertRaises(ValueError):
            self.bind(attempt='b')
        for key, value in [('role', 'reviewer'), ('member', 'two'), ('cached', True),
                           ('outcome', 'running'), ('task_id', 'other'), ('task_kind', 'script')]:
            with self.subTest(key=key), patch.dict(self.attempt, {key: value}), self.assertRaises(ValueError):
                self.bind()
        with patch.dict(self.session, mode='read-only'), self.assertRaises(ValueError):
            self.bind()
        self.sessions.clear()
        with self.assertRaises(ValueError):
            self.bind()

    def _current_session(self, reviewer):
        self.attempt['worker'] = 'current_session'
        route = dict(version=auto_route.ROUTE_VERSION, channel='current_session', author='one', reviewer=reviewer,
                     member='one', pm='one', task_kind='code', task_profile='development', cwd=str(self.project),
                     mode='quality', risk='high', verifiability='strong', requested_mode='auto', effort=None,
                     model='current_session', fallback_to_preset=False, reason='self', reason_code='pm_author',
                     member_mode=None)
        self.brief.write_text(self.header.replace('复核 two', f'复核 {reviewer}') + auto_route.render_route(route))
        return route

    def test_pm_author_needs_matching_review_workspace(self):
        route = self._current_session('two')
        with self.assertRaises(ValueError):
            self.bind()
        self.session.update(worker='two_ro', worker_member='two', mode='read-only')
        self.assertIn('project', self.bind())
        local = self.root / 'local.py'
        local.write_text('x = 2')
        with self.assertRaises(ValueError):
            self.bind(local)
        with self.assertRaises(ValueError):
            self.bind(local, attempt='not-registered')
        route['cwd'] = str(self.root)
        self.brief.write_text(self.header + auto_route.render_route(route))
        with self.assertRaises(ValueError):
            self.bind()

    def test_default_reviewer_is_limited_to_matching_review_channels(self):
        for reviewer in ('aws_quick', 'claude'):
            with self.subTest(reviewer=reviewer):
                self._current_session(reviewer)
                self.session.update(worker=reviewer, worker_member=reviewer, mode='default')
                self.assertIn('project', self.bind())
                for mode in ('workspace-write', 'terminal-default'):
                    with patch.dict(self.session, mode=mode), self.assertRaises(ValueError):
                        self.bind()
                for field in ('worker', 'worker_member'):
                    with patch.dict(self.session, {field: 'codex_rw'}), self.assertRaises(ValueError):
                        self.bind()
        self._current_session('gemini_pi')
        self.session.update(worker='gemini_pi', worker_member='gemini_pi', mode='default')
        with self.assertRaises(ValueError):
            self.bind()

    def test_explicit_channels_cannot_write_with_default_mode(self):
        for worker, member in (('codex_rw', 'codex'), ('deepseek_rw', 'deepseek'), ('aws_quick', 'aws_quick')):
            with self.subTest(worker=worker):
                self.brief.write_text(self.header.replace('主写 one', f'主写 {member}'))
                self.attempt.update(worker=worker, member=member)
                self.session.update(worker=worker, worker_member=member, mode='default')
                with self.assertRaises(ValueError):
                    self.bind()

    def test_default_reviewer_does_not_set_the_author_write_scope(self):
        self.brief.write_text(self.header.replace('复核 two', '复核 claude'))
        self.session.update(worker='claude', worker_member='claude', mode='default')
        local = self.root / 'local.py'
        local.write_text('x = 2')
        self.assertEqual(list(self.bind(local)['files']), ['local.py'])

    def test_external_writer_cannot_substitute_hub_sources(self):
        local = self.root / 'local.py'
        local.write_text('x = 2')
        with self.assertRaises(ValueError):
            self.bind(local)
        self.session.update(cwd=str(self.root), initial_cwd=str(self.root), project_root=str(self.root))
        self.assertEqual(list(self.bind(local)['files']), ['local.py'])

    def test_outside_mixed_nested_ignored_linked_and_duplicate_paths(self):
        other = self.root.parent / 'other'
        other.write_text('pass')
        link = self.project / 'alias.ts'
        link.symlink_to(self.file)
        nested = self.project / 'nested'
        (nested / '.git').mkdir(parents=True)
        sub = nested / 'nested.ts'
        sub.write_text('pass')
        (self.project / '.gitignore').write_text('cache/\n')
        hidden = self.project / 'cache' / 'data.ts'
        hidden.parent.mkdir()
        hidden.write_text('pass')
        for files in [(other,), (self.file, self.brief), (self.file, self.file), (link,), (sub,),
                      (hidden,), (self.project / '.git' / 'HEAD',)]:
            with self.subTest(files=files), self.assertRaises(ValueError):
                self.bind(*files)


class PersistedProjectBindingTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.base / 'project'
        self.project.mkdir()
        self.index = self.base / 'task_sessions.json'
        self.enterContext(patch.dict(os.environ, {
            'COWORK_SESSIONS_FILE': str(self.base / 'bindings.json'),
            'COWORK_TASK_SESSIONS_FILE': str(self.index),
            'COWORK_USAGE_FILE': str(self.base / 'ledger.jsonl'),
            'COWORK_QUOTA_FILE': str(self.base / 'quota.json'),
            'COWORK_PROVIDER_QUOTA_CACHE': str(self.base / 'provider.json'),
            'COWORK_ACTIVE_PM': 'codex',
        }))

    def test_worker_modes(self):
        for mode, workers in (
            ('read-only', ('deepseek', 'deepseek_ro', 'aws_quick')),
            ('workspace-write', ('deepseek_rw',)),
            ('default', ('gemini_pi', 'claude')),
        ):
            for worker in workers:
                with self.subTest(worker=worker):
                    self.assertEqual(sessions.worker_mode(worker, {}), mode)

    def test_binding_success_failure_and_rebuild_preserve_the_first_directory(self):
        (self.project / '.git').mkdir()
        child = self.project / 'sub'
        child.mkdir()
        args = (('codex', 'main'), 'agy_rw', {'member_id': 'agy_worker'})
        key, first = sessions.binding_scope(*args, str(self.project))
        same_key, second = sessions.binding_scope(*args, str(child))
        self.assertEqual(key, same_key)
        sessions.remember_session(key, first, 'original', error='interrupted')
        sessions.update_success(key, second, 'original')
        self.assertEqual(sessions.get_binding(key)['initial_cwd'], str(self.project))
        sessions.remember_session(key, second, 'original', error='interrupted')
        self.assertEqual(sessions.get_binding(key)['initial_cwd'], str(self.project))
        sessions.update_success(key, second, 'fresh', rebuilt_reason='fresh_session')
        self.assertEqual(sessions.get_binding(key)['initial_cwd'], str(child))

    def test_v1_migration_preserves_origin_and_unverified_terminal_mode(self):
        old = dict(member='deepseek_rw', protocol='deepseek', cwd=str(self.project), session_id='legacy')
        moved = dict(old, initial_cwd=str(self.base))
        self.index.write_text(json.dumps({'schema_version': 1, 'tasks': {'a': old, 'b': moved}}))
        sessions.record_task_session('other', member='claude', protocol='claude', session_id='new',
                                     cwd=str(self.project))
        for task, origin in (('a', self.project), ('b', self.base)):
            row = sessions.get_task_session(task)
            self.assertEqual((row['initial_cwd'], row['mode']), (str(origin), 'terminal-default'))

    def test_agy_resumes_across_directories_without_reassigning_the_origin(self):
        other = self.base / 'other'
        other.mkdir()
        args = dict(member='agy_rw', worker_member='agy_worker', protocol='agy')
        sessions.record_task_session('task', **args, session_id='first', cwd=str(self.project))
        query = dict(worker='agy_rw', worker_member='agy_worker', protocol='agy',
                     mode='workspace-write', cwd=str(other), model=None, effort=None)
        self.assertEqual(sessions.select_task_session('task', **query)['session_id'], 'first')
        for change in ({'mode': 'read-only'}, {'worker_member': 'other'}, {'protocol': 'codex'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                sessions.select_task_session('task', **(query | change))
        sessions.record_task_session('task', **args, session_id='first', cwd=str(other))
        row, = sessions.list_task_sessions(task_id='task')
        self.assertEqual((row['initial_cwd'], row['cwd'], row['project_root']),
                         (str(self.project), str(other), str(other)))
        sessions.record_task_session('task', **args, session_id='next', cwd=str(other))
        row, = sessions.list_task_sessions(task_id='task')
        self.assertEqual((row['session_id'], row['initial_cwd']), ('next', str(other)))

    def _invoke(self, *args, expected=0):
        with redirect_stdout(io.StringIO()) as output:
            rc = cli.main(list(map(str, args)))
        self.assertEqual(rc, expected, output.getvalue())
        return json.loads(output.getvalue())

    def test_check_and_delivery_use_the_persisted_external_scope(self):
        hub = self.base / 'hub'
        tests = hub / 'tests'
        tests.mkdir(parents=True)
        env = dict(PATH=os.defpath, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        for directory in (hub, self.project):
            subprocess.run(['git', 'init', '-q', '--template='], cwd=directory, env=env, check=True)
            subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                            'commit', '-q', '--allow-empty', '-m', 'base'], cwd=directory, env=env, check=True)
        source = self.project / 'result.py'
        source.write_text('value = 42\n')
        local = hub / 'local.py'
        local.write_text('value = 42\n')
        name = 'test_external_' + uuid.uuid4().hex
        self.addCleanup(sys.modules.pop, name, None)
        (tests / (name + '.py')).write_text(
            'import unittest, runpy\nclass Probe(unittest.TestCase):\n'
            '    def test_result(self):\n'
            '        self.assertEqual(runpy.run_path("../project/result.py")["value"], 42)\n')
        self.enterContext(patch.object(verification, 'ROOT', hub))
        self.enterContext(patch.object(verification, '_STORE', self.base / 'records'))
        self.enterContext(patch.object(cli, 'ROOT', hub))
        fingerprint = cli.workspace_fingerprint
        self.enterContext(patch.object(cli, 'workspace_fingerprint', lambda root=hub: fingerprint(root)))
        sessions.set_active_main(('codex', 'local-check'))
        for worker, member, protocol in (('gemini_pi', 'gemini_pi', 'pi'), ('claude', 'claude', 'claude'),
                                         ('deepseek_rw', 'deepseek', 'deepseek'), ('aws_quick', 'aws_quick', 'quick')):
            with self.subTest(worker=worker):
                task = 'check-' + worker
                folder = hub / 'tasks' / task
                folder.mkdir(parents=True)
                current = worker == 'aws_quick'
                author, reviewer = ('codex', member) if current else (member, 'grok')
                header = f'# {task}\n\ncode\n\nPM codex · 主写 {author} · 复核 {reviewer}\n'
                if current:
                    route = auto_route.select_route('code', 'development', reviewer=reviewer, cwd=self.project)
                    header += auto_route.render_route(route)
                (folder / 'brief.md').write_text(header)
                (folder / 'author.log').write_text('result.py')
                (folder / 'review.md').write_text('VERDICT: APPROVE')
                attempt = budget.begin_dispatch(member=author, worker='current_session' if current else worker,
                                                task_id=task, task_kind='code', role='author')
                budget.finish_dispatch(attempt)
                session = dict(member=worker, worker_member=member, protocol=protocol,
                               session_id='session-' + worker, cwd=str(self.project))
                sessions.record_task_session(task, **session)
                row = sessions.get_task_session(task, worker=worker)
                self.assertEqual(row.get('initial_cwd'), str(self.project))
                check = ['check', '--json', '--bind', task, attempt, '--delivery-file']
                rejected = self._invoke(*check, local, expected=1)
                self.assertIn('external task cannot deliver hub files', rejected['reason'])
                report = self._invoke(*check, source)
                self.assertEqual(report['tests']['ran'], 1)
                self.assertEqual(report['bindings'][0]['project']['fingerprint'], fingerprint(self.project))
                gate = ['gate', 'check-delivery', '--task-dir', folder, '--task-id', task, '--attempt-id', attempt,
                        '--task-kind', 'code', '--author', author, '--reviewer', reviewer,
                        '--author-log', folder / 'author.log', '--review-file', folder / 'review.md',
                        '--verify-evidence', report['verify_evidence'], '--delivery-file', source]
                for mode in ('terminal-default', 'workspace-write' if current else 'read-only'):
                    sessions.delete_task_session(task)
                    sessions.record_task_session(task, **session, mode=mode)
                    self.assertIn('matching registered project', self._invoke(*gate, expected=1)['reason'])
                sessions.delete_task_session(task)
                sessions.record_task_session(task, **session)
                self.assertTrue(self._invoke(*gate)['ok'])
                self.assertEqual(len(budget.ledger_snapshot(task_id=task)['acceptances']), 1)
