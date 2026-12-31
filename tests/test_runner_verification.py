import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from cowork import cli, gate, verification


def isolated_runner(case, root):
    store = Path(case.enterContext(tempfile.TemporaryDirectory())).resolve() / 'records'
    case.enterContext(patch.object(verification, '_STORE', store))
    case.enterContext(patch.object(verification, 'ROOT', root))
    case.enterContext(patch.object(cli, 'ROOT', root))
    case.enterContext(patch.object(cli, 'status', return_value={'databases': {}}))
    original = cli.workspace_fingerprint

    def snapshot():
        records = b'# branch.oid ' + b'a' * 40 + b'\0'
        for item in sorted(root.rglob('*')):
            if item.is_file():
                records += b'? ' + os.fsencode(item.relative_to(root)) + b'\0'
        with patch.object(cli.subprocess, 'check_output', return_value=records):
            return original(root)

    case.enterContext(patch.object(cli, 'workspace_fingerprint', side_effect=snapshot))
    folder = root / 'tests'
    folder.mkdir()
    name = 'test_local_' + uuid.uuid4().hex
    case.addCleanup(sys.modules.pop, name, None)
    test = folder / (name + '.py')
    test.write_text('import unittest\nfrom pathlib import Path\nclass Probe(unittest.TestCase):\n'
                    '    def test_probe(self):\n        self.assertTrue(Path("brief.md").is_file())\n')
    return test


class RunnerVerificationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.test = isolated_runner(self, self.root)
        self.store = verification._STORE
        for name in ('brief.md', 'author', 'review'):
            (self.root / name).write_text('approved')
        (self.root / 'review').write_text('VERDICT: PASS')
        self.enterContext(patch.object(gate.budget, 'ledger_snapshot', return_value=dict(acceptances=[], attempts=[
            dict(member='one', role='author', outcome='ok', task_id=task, attempt_id=aid, task_kind=kind)
            for task, aid, kind in ((self.root.name, 'a', 'code'), ('other', 'b', 'script'))])))
        self.first = self.root / 'first.py'
        self.second = self.root / 'second.py'
        self.third = self.root / 'third.py'
        for file in (self.first, self.second, self.third):
            file.write_text('x = 5\n')
        self.groups = [((self.root.name, 'a'), [self.first, self.second])]
        self.enterContext(patch.object(gate, 'load_team', return_value={}))
        self.enterContext(patch.object(gate, 'check_role', return_value=dict(ok=True, author='one', reviewer='two')))
        self.record = self.enterContext(patch.object(gate.budget, 'record_acceptance'))
        self.args = dict(task_kind='code', author='one', reviewer='two', task_dir=self.root, task_id=self.root.name,
                         attempt_id='a', delivery_files=[self.first, self.second], author_log=self.root / 'author',
                         review_file=self.root / 'review')

    def issue(self):
        result = verification.run(self.groups)
        self.assertTrue(result['ok'], result)
        self.args['verify_evidence'] = Path(result['verify_evidence'])
        return result

    def reject(self, **overrides):
        with self.assertRaises(gate.GateInputError):
            gate.check_delivery(**dict(self.args, **overrides))
        self.record.assert_not_called()

    def invoke(self, args):
        with redirect_stdout(io.StringIO()) as out:
            rc = cli.main(list(map(str, args)))
        return rc, json.loads(out.getvalue())

    def test_check_isolates_active_pm_and_restores_it_after_failure(self):
        self.test.write_text('import os\n' + self.test.read_text() +
                             '        self.assertNotIn("COWORK_ACTIVE_PM", os.environ)\n')
        with patch.dict(os.environ, COWORK_ACTIVE_PM='antigravity'):
            self.assertTrue(cli.check()['ok'])
            self.assertEqual(os.environ['COWORK_ACTIVE_PM'], 'antigravity')
            with patch.object(unittest.TestLoader, 'discover', side_effect=RuntimeError('discovery failed')):
                self.assertFalse(cli.check()['ok'])
            self.assertEqual(os.environ['COWORK_ACTIVE_PM'], 'antigravity')

    def test_preflight_rejects_invalid_files_before_check(self):
        with patch.object(cli, 'check', side_effect=AssertionError):
            for content in (b'', b'  ', b'x = 1 # rejected', b'\xff', b'x = 1\x00', b'if :'):
                self.second.write_bytes(content)
                with self.subTest(content=content), self.assertRaises(ValueError):
                    verification.run(self.groups)
            self.second.unlink()
            self.second.symlink_to(self.third)
            with self.assertRaises(ValueError):
                verification.run(self.groups)
        self.assertFalse(self.store.exists())

    def test_preflight_accepts_unchanged_baseline_comments(self):
        self.first.write_text('x = 1 # existing\n')
        with patch('cowork.annotation_guard._head', return_value=self.first.read_text()):
            self.issue()

    def test_cli_two_groups_one_run(self):
        other = self.root / 'other'
        other.mkdir()
        (other / 'brief.md').write_text('other')
        with patch.object(cli, 'check', wraps=cli.check) as check:
            rc, payload = self.invoke(['check', '--json', '--bind', self.root.name, 'a', '--delivery-file', self.first,
                                       '--delivery-file', self.second, '--bind', 'other', 'b', '--delivery-file', self.third])
            check.assert_called_once_with()
        self.assertEqual(rc, 0, payload)
        self.assertEqual(payload['tests']['ran'], 1)
        self.assertIn('test_probe', payload['tests']['stderr'])
        receipt = Path(payload['verify_evidence'])
        self.assertFalse(receipt.is_relative_to(self.root))
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o700)
        for folder, attempt, kind, files in ((self.root, 'a', 'code', [self.second, self.first]), (other, 'b', 'script', [self.third])):
            args = ['gate', 'check-delivery', '--verify-evidence', receipt, '--author', 'one', '--reviewer', 'two',
                    '--task-kind', kind, '--task-dir', folder, '--task-id', folder.name, '--attempt-id', attempt,
                    '--author-log', self.root / 'author', '--review-file', self.root / 'review']
            for file in files:
                args.extend(['--delivery-file', file])
            rc, result = self.invoke(args)
            self.assertEqual(rc, 0, result)
        self.assertEqual(self.record.call_count, 2)

    def test_unsigned_and_modified_results(self):
        report = self.issue()
        copy = self.store.parent / 'submitted.json'
        copy.write_text(json.dumps(report))
        self.assertTrue(gate._check_delivery_impl(**dict(self.args, verify_evidence=copy))['ok'])
        local = self.root / 'submitted.json'
        local.write_text(copy.read_text())
        self.reject(verify_evidence=local)
        for changed in ({'tests': {'ran': 1, 'returncode': 0}}, {'run_id': 'f' * 64},
                        {'tests': dict(report['tests'], ran=True)}, {'tests': dict(report['tests'], ran=20)},
                        {'tests': dict(report['tests'], stderr='pass')}, {'bindings': []},
                        {'command': 'not a runner'}, {'behavior': {'action': 'not a runner'}}, {'issued_at': 0}):
            copy.write_text(json.dumps(dict(report, **changed)))
            self.reject(verify_evidence=copy)
        with patch.dict(os.environ, HOME=str(self.root), COWORK_VERIFICATION_DIR=str(self.root)):
            self.args['verify_evidence'].write_text(json.dumps(dict(report, tests={'ran': 9})))
            self.reject()

    def test_binding_and_expiry(self):
        report = self.issue()
        for args in (dict(task_id=None), dict(attempt_id=None), dict(attempt_id='b'), dict(task_id='changed'),
                     dict(delivery_files=[self.first]), dict(delivery_files=[self.first, self.third]),
                     dict(delivery_files=[self.first, self.second, self.third])):
            self.reject(**args)
        for offset in (-1, 3600):
            with patch.object(verification.time, 'time', return_value=report['issued_at'] + offset):
                self.reject()
        self.first.write_text('x = 6\n')
        self.reject()
        self.first.write_text('x = 5 # blocked\n')
        with self.assertRaisesRegex(gate.GateInputError, '注释'):
            gate.check_delivery(**self.args)

    def test_untracked_workspace_changes(self):
        self.issue()
        for name in ('scripts/new', '.agents/skills/probe/SKILL.md', 'script.py'):
            file = self.root / name
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text('pass')
            with self.subTest(name=name):
                self.reject(require_matching_fingerprint=False)
            file.unlink()
        self.assertTrue(gate.check_delivery(**self.args)['ok'])

    def test_linked_inputs_and_store(self):
        report = self.issue()
        receipt = Path(report['verify_evidence'])
        alias = self.root / 'alias.json'
        alias.symlink_to(receipt)
        self.reject(verify_evidence=alias)
        folder = self.root / 'link'
        folder.symlink_to(self.store, target_is_directory=True)
        self.reject(verify_evidence=folder / receipt.name)
        self.first.unlink()
        self.first.symlink_to(self.third)
        self.reject()
        self.first.unlink()
        self.first.write_text('x = 5\n')
        alias.unlink()
        folder.unlink()
        key = self.store / 'runner.key'
        key.rename(self.store / 'other')
        key.symlink_to(self.store / 'other')
        self.reject()

    def test_changed_during_execution(self):
        self.test.write_text(self.test.read_text() + '        Path("first.py").write_text("x = 7")\n')
        with self.assertRaisesRegex(ValueError, 'changed during check'):
            verification.run(self.groups)
        self.assertFalse(self.store.exists())

    def test_skipped_failed_empty_do_not_issue(self):
        source = self.test.read_text()
        for extra in ('        self.skipTest("no")\n', '        self.fail("no")\n', ''):
            self.test.write_text(source + extra if extra else '')
            sys.modules.pop(self.test.stem, None)
            result = verification.run(self.groups)
            self.assertFalse(result['ok'])
            self.assertNotIn('run_id', result)
            self.assertFalse(self.store.exists())

    def test_missing_or_duplicate_binding_refused_before_execution(self):
        with patch.object(cli, 'check', side_effect=AssertionError):
            for groups in ([], [(('t', 'a'), [])], self.groups * 2, [(('t', ''), [self.first])]):
                with self.assertRaises(ValueError):
                    verification.run(groups)
            with patch.object(cli, 'workspace_fingerprint', return_value=None), self.assertRaises(ValueError):
                verification.run(self.groups)

    def test_reuse_rebinds_without_running_tests(self):
        with patch.dict(os.environ, COWORK_NO_VERIFY_REUSE="0"), patch.object(cli, "check", wraps=cli.check) as check:
            original = self.issue()
            rc, report = self.invoke(["check", "--json", "--bind", self.root.name, "new", "--delivery-file", self.third])
            self.assertEqual(rc, 0)
            check.assert_called_once_with()
            self.assertTrue(report["reused"])
            self.assertEqual(report["reused_from_run_id"], original["run_id"])
            self.assertNotEqual(report["run_id"], original["run_id"])
            for field in ("tests", "syntax"):
                self.assertEqual(report[field], original[field])
            receipt = Path(report["verify_evidence"])
            verification.verify(report, receipt, self.root, self.root.name, "new", [self.third])
            with self.assertRaises(ValueError):
                verification.verify(report, receipt, self.root, self.root.name, "a", [self.first, self.second])

    def test_rebound_receipt_is_never_a_reuse_source(self):
        with patch.dict(os.environ, COWORK_NO_VERIFY_REUSE="0"), patch.object(cli, "check", wraps=cli.check) as check:
            original = self.issue()
            rebound = self.issue()
            self.assertEqual(rebound["reused_from_run_id"], original["run_id"])
            Path(original["verify_evidence"]).unlink()
            self.assertNotIn("reused", self.issue())
            self.assertEqual(check.call_count, 2)

    def test_reuse_misses_on_byte_change_and_opt_out(self):
        with patch.object(cli, "check", wraps=cli.check) as check:
            self.issue()
            self.third.write_text("x = 4\n")
            self.assertNotIn("reused", self.issue())
            with patch.dict(os.environ, COWORK_NO_VERIFY_REUSE="1"):
                self.assertNotIn("reused", self.issue())
            self.assertEqual(check.call_count, 3)

    def test_reuse_misses_on_corrupt_record_or_receipt(self):
        with patch.object(cli, "check", wraps=cli.check) as check:
            for suffix in (".record", ".json"):
                report = self.issue()
                path = Path(report["verify_evidence"]).with_suffix(suffix)
                path.write_bytes(path.read_bytes() + b" ")
                self.assertNotIn("reused", self.issue())
                self.third.write_text(self.third.read_text() + "\n")
            self.assertEqual(check.call_count, 4)

    def test_reuse_cannot_extend_original_ttl(self):
        with patch.dict(os.environ, COWORK_NO_VERIFY_REUSE="0"), patch.object(cli, "check", wraps=cli.check) as check:
            report = self.issue()
            expiry = report["issued_at"] + verification._TTL
            with patch.object(verification.time, "time", return_value=expiry - 1):
                self.assertTrue(self.issue()["reused"])
            with patch.object(verification.time, "time", return_value=expiry):
                self.assertNotIn("reused", self.issue())
            self.assertEqual(check.call_count, 2)

    def test_rebound_receipt_expires_at_original_deadline(self):
        with patch.dict(os.environ, COWORK_NO_VERIFY_REUSE="0"):
            original = self.issue()
            with patch.object(verification.time, "time", return_value=original["issued_at"] + 3599):
                rebound = verification.run([((self.root.name, "new"), [self.third])])
                self.assertTrue(rebound["reused"])
                self.assertNotEqual(rebound["run_id"], original["run_id"])
                receipt = Path(rebound["verify_evidence"])
                verification.verify(rebound, receipt, self.root, self.root.name, "new", [self.third])
            with patch.object(verification.time, "time", return_value=original["issued_at"] + 3600):
                with self.assertRaisesRegex(ValueError, "expired"):
                    verification.verify(rebound, receipt, self.root, self.root.name, "new", [self.third])
            self.assertEqual(rebound["issued_at"], original["issued_at"])

    def test_reuse_checks_snapshot_again_before_signing(self):
        self.issue()
        original = verification._reusable

        def change(*args):
            result = original(*args)
            self.second.write_text("x = 4\n")
            return result

        with patch.dict(os.environ, COWORK_NO_VERIFY_REUSE="0"), patch.object(verification, "_reusable", side_effect=change), \
                patch.object(cli, "check", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "changed during check"):
                verification.run(self.groups)
        self.assertEqual(len(list(self.store.glob("*.record"))), 1)
