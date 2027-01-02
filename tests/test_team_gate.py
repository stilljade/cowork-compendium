import hashlib
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import manage
from cowork import budget, gate as team_gate, pm, verification
from cowork.cli import gate_main
from tests._helpers import patch_unpaused_team
from tests.test_runner_verification import isolated_runner


class TeamGateTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.
        from cowork import config
        team_gate_load = mock.patch.object(team_gate, "load_team", side_effect=config.load_team)
        team_gate_load.start()
        self.addCleanup(team_gate_load.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enterContext(mock.patch.dict(
            os.environ, COWORK_USAGE_FILE=str(self.root / "ledger.jsonl"), COWORK_NO_REEXEC="1",
        ))
        os.environ.pop("COWORK_ACTIVE_PM", None)
        for name in ('brief.md', 'thread.md', 'author.log', 'review.md'):
            (self.root / name).write_text('evidence', encoding='utf-8')
        (self.root / 'review.md').write_text('VERDICT: PASS')
        self.artifact = self.root / 'result.md'
        self.artifact.write_text('潮水退了。', encoding='utf-8')
        self.delivery = dict(task_dir=self.root, author='codex', reviewer='deepseek', author_log=self.root / 'author.log', review_file=self.root / 'review.md', delivery_files=[self.artifact])

    def test_role(self):
        team = team_gate.load_team()
        pm = 'deepseek'
        pm_reviewer = next(
            mid for mid, cfg in team['members'].items()
            if mid != pm and cfg['family'] != team['members'][pm]['family']
            and mid in ('codex', 'deepseek', 'agy_worker', 'claude')
        )
        self.assertTrue(team_gate.check_role('codex', 'deepseek')['ok'])
        with self.assertRaisesRegex(ValueError, 'paused'):
            team_gate.check_role('antigravity', 'deepseek')
        self.assertTrue(team_gate.check_role('agy_worker', 'deepseek')['ok'])
        with self.assertRaisesRegex(ValueError, 'PM author'):
            team_gate.check_role(pm, pm_reviewer)
        self.assertTrue(team_gate.check_role(pm, pm_reviewer, fallback_reason='fallback', fallback_evidence=self.root / 'review.md')['ok'])
        for author, reviewer in [('codex', 'claude'), ('codex', 'codex'), ('unknown', 'deepseek')]:
            with self.assertRaises(ValueError):
                team_gate.check_role(author, reviewer)

    def test_gemini_delivery_limits(self):
        delivery = dict(self.delivery, author="gemini_pi", reviewer="codex")
        self.assertTrue(team_gate.check_delivery(**delivery, task_kind="writing")["ok"])
        team = team_gate.load_team()
        team["members"]["gemini_pi"]["reviewer_families"] = ["gpt"]
        with self.assertRaisesRegex(ValueError, "reviewer family"):
            team_gate.check_delivery(**dict(delivery, reviewer="deepseek"), task_kind="writing", team=team)

    def test_review_error_log(self):
        review = self.delivery["review_file"]
        review.write_text("[ERROR] failed\nPASS")
        with self.assertRaisesRegex(ValueError, "review file appears to be an error log, not a review"):
            team_gate.check_delivery(**self.delivery, task_kind="code")
        review.write_text("VERDICT: PASS\n[ERROR] quoted example")
        self.assertTrue(team_gate.check_delivery(**self._delivery_attempt(), verify_evidence=self.verify)["ok"])

    def _delivery_attempt(self, author="codex"):
        task_id = self.root.name
        attempt_id = budget.begin_dispatch(
            member=author, worker="agy_rw" if author == "agy_worker" else "codex_rw",
            task_kind="code", task_id=task_id, role="author"
        )
        budget.finish_dispatch(attempt_id)
        isolated_runner(self, self.root.resolve())
        result = verification.run([((task_id, attempt_id), [self.artifact])])
        self.verify = Path(result['verify_evidence'])
        return dict(self.delivery, author=author, task_kind="code", task_id=task_id, attempt_id=attempt_id)

    def _assert_delivery_status(self, delivery, status, failed_reviews):
        task_id = delivery["task_id"]
        snapshot = budget.ledger_snapshot(task_id=task_id)
        (row,) = pm.board(snapshot, task_id=task_id)
        self.assertEqual(row["attempt_id"], delivery["attempt_id"])
        self.assertEqual((row["status"], row["failed_reviews"]), (status, failed_reviews))
        self.assertEqual(len(snapshot["acceptances"]), int(status != "needs_review"))

    def test_invalid_verification_evidence_preserves_attempt_for_retry(self):
        delivery = self._delivery_attempt()
        delivery["review_file"].write_text("VERDICT: APPROVE\n")
        verification = self.root / "verify.txt"
        verification.write_text("tests passed")
        with self.assertRaisesRegex(ValueError, "JSON object file") as caught:
            team_gate.check_delivery(**delivery, verify_evidence=verification)
        self._assert_delivery_status(delivery, "needs_review", 0)
        self.assertIsInstance(caught.exception, team_gate.GateInputError)
        verification.write_text(json.dumps({"ok": True, "tests": {"ran": 1, "returncode": 0, "skipped": 0}}))
        with self.assertRaisesRegex(team_gate.GateInputError, 'trusted check'):
            team_gate.check_delivery(**delivery, verify_evidence=verification)
        self._assert_delivery_status(delivery, "needs_review", 0)
        self.assertTrue(team_gate.check_delivery(**delivery, verify_evidence=self.verify)["ok"])
        self._assert_delivery_status(delivery, "review_passed", 0)

    def test_reject_review_preserves_attempt_for_approving_review(self):
        delivery = self._delivery_attempt()
        delivery["review_file"].write_text("  ## **Verdict: reject**\nVERDICT: APPROVE\n")
        with self.assertRaisesRegex(ValueError, "review file verdict is REJECT") as caught:
            team_gate.check_delivery(**delivery)
        self._assert_delivery_status(delivery, "needs_review", 0)
        self.assertIsInstance(caught.exception, team_gate.GateInputError)
        delivery["review_file"].write_text("**VERDICT: APPROVE**\nVERDICT: REJECT\n")
        with self.assertRaises(team_gate.GateInputError):
            team_gate.check_delivery(**delivery, verify_evidence=self.verify)
        delivery["review_file"].write_text("VERDICT: APPROVE")
        self.assertTrue(team_gate.check_delivery(**delivery, verify_evidence=self.verify)["ok"])
        self._assert_delivery_status(delivery, "review_passed", 0)

    def test_bad_paths_and_missing_fingerprint_do_not_consume_attempt(self):
        delivery = self._delivery_attempt()
        for args in ({"review_file": None}, {"author_log": self.root / "missing"},
                     {"require_matching_fingerprint": True}, {"verify_evidence": 42}):
            with self.subTest(args=args), self.assertRaises(team_gate.GateInputError):
                team_gate.check_delivery(**{**delivery, **args})
            self._assert_delivery_status(delivery, "needs_review", 0)
        self.assertTrue(team_gate.check_delivery(**delivery, verify_evidence=self.verify)["ok"])
        self._assert_delivery_status(delivery, "review_passed", 0)

    def test_review_verdict_variants_and_scan_windows(self):
        delivery = self._delivery_attempt()
        review = delivery["review_file"]
        window = 32 * 1024
        for report in (
            "VERDICT: FAIL", "- `VERDICT: FAIL`", "**VERDICT**: REJECT",
            "VERDICT: REJECTED", "> _Verdict: fAiLeD_", "`VERDICT: REJECT`",
            "正文" * 1000 + "\nVERDICT: REJECT",
            ("x" * window + "\nVERDICT: FAIL\n").ljust(2 * window),
            "x" * 70000 + "\nVERDICT: REJECT",
            "x" * 70000 + "\n" + "VERDICT: FAIL\n".ljust(window),
        ):
            with self.subTest(prefix=report[:32], length=len(report)):
                review.write_text(report)
                with self.assertRaises(team_gate.GateInputError):
                    team_gate.check_delivery(**delivery)
                self._assert_delivery_status(delivery, "needs_review", 0)
        review.write_text("VERDICT: PASS\n" + "x" * 70000 + "\nVERDICT: REJECT")
        with self.assertRaises(team_gate.GateInputError):
            team_gate.check_delivery(**delivery, verify_evidence=self.verify)
        review.write_text("VERDICT: PASSED")
        self.assertTrue(team_gate.check_delivery(**delivery, verify_evidence=self.verify)["ok"])
        self._assert_delivery_status(delivery, "review_passed", 0)

    def test_verdict_rejects_negatives_anywhere_in_long_reviews(self):
        review = self.delivery["review_file"]
        padding = "x" * 100000 + "\n"
        for negative in ("FAIL", "FAILED", "REJECT", "REJECTED", "REQUEST_CHANGES"):
            for prefix in ("", padding, "VERDICT: PASS\n" + padding):
                with self.subTest(negative=negative, prefix_length=len(prefix)):
                    review.write_text(prefix + "VERDICT: " + negative + "\n" + padding + "VERDICT: APPROVED")
                    with self.assertRaisesRegex(team_gate.GateInputError, negative):
                        team_gate._review_verdict(review)
        for value in ("PASS", "APPROVE", "APPROVED", "PASSED"):
            review.write_text(padding + "## **Verdict: " + value.lower() + "**")
            self.assertEqual(team_gate._review_verdict(review), value)

    def test_tail_window_ignores_partial_line(self):
        delivery = self._delivery_attempt()
        delivery["review_file"].write_text("VERDICT: PASS\n" + "x" * 70000 + "VERDICT: FAIL\n".ljust(32 * 1024))
        self.assertTrue(team_gate.check_delivery(**delivery, verify_evidence=self.verify)["ok"])
        self._assert_delivery_status(delivery, "review_passed", 0)

    def test_invalid_status_fields_preserve_attempt(self):
        delivery = self._delivery_attempt()
        verification = self.root / "verify.json"
        for data in (
            {"all_ok": True}, {}, {"returncode": "0"}, {"returncode": False},
            {"ok": 1}, {"ok": False, "returncode": None},
            {"ok": True, "tests": {"returncode": 0.0}},
        ):
            with self.subTest(data=data):
                verification.write_text(json.dumps(data))
                with self.assertRaises(team_gate.GateInputError):
                    team_gate.check_delivery(**delivery, verify_evidence=verification)
                self._assert_delivery_status(delivery, "needs_review", 0)
        verification.write_text(json.dumps({"tests": {"ran": 1, "returncode": 0, "skipped": 0}}))
        with self.assertRaisesRegex(team_gate.GateInputError, 'trusted check'):
            team_gate.check_delivery(**delivery, verify_evidence=verification)
        self._assert_delivery_status(delivery, "needs_review", 0)
        self.assertTrue(team_gate.check_delivery(**delivery, verify_evidence=self.verify)["ok"])
        self._assert_delivery_status(delivery, "review_passed", 0)

    def test_review_without_verdict_blocked(self):
        delivery = self._delivery_attempt()
        for text in ("Reviewed and approved.", "VERDICT: PASS_PENDING", "VERDICT: PASS\nVERDICT: REQUEST_CHANGES"):
            delivery["review_file"].write_text(text)
            with self.assertRaises(team_gate.GateInputError):
                team_gate.check_delivery(**delivery, verify_evidence=self.verify)
        self._assert_delivery_status(delivery, "needs_review", 0)

    def test_unsigned_failure_cannot_consume_attempt(self):
        delivery = self._delivery_attempt()
        verification = self.root / "verify.json"
        verification.write_text(json.dumps({"ok": False, "returncode": 1}))
        with self.assertRaisesRegex(team_gate.GateInputError, "trusted check"):
            team_gate.check_delivery(**delivery, verify_evidence=verification)
        self._assert_delivery_status(delivery, "needs_review", 0)

    def test_same_family_review_records_failed_acceptance(self):
        delivery = dict(self._delivery_attempt(), reviewer="claude")
        with self.assertRaisesRegex(ValueError, "same-family review forbidden"):
            team_gate.check_delivery(**delivery)
        self._assert_delivery_status(delivery, "rework", 1)

    def test_delivery_files(self):
        self.assertTrue(team_gate.check_delivery(**self._delivery_attempt(), verify_evidence=self.verify)['ok'])
        for name in ('brief.md', 'author.log', 'review.md'):
            path = self.root / name
            path.unlink()
            with self.assertRaises(ValueError):
                team_gate.check_delivery(**self.delivery, task_kind="code")
            path.write_text('evidence')
        os.link(self.root / 'author.log', self.root / 'hardlink')
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**{**self.delivery, 'review_file': self.root / 'hardlink'}, task_kind='code')
        (self.root / 'review.md').unlink()
        (self.root / 'review.md').symlink_to(self.root / 'author.log')
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**self.delivery, task_kind="code")

    def test_text_delivery_needs_no_web_receipt(self):
        for kind in ('research', 'planning', 'writing', 'doc_review', 'second_opinion'):
            with self.subTest(kind=kind):
                self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind=kind)['ok'])
                self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind=kind, web_receipt='missing')['ok'])

    def test_web_gate(self):
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**self.delivery, task_kind='image')
        receipt = self.root / 'receipt.json'
        data = {'task_id': self.root.name, 'frozen_file': str(self.root / 'author.log'), 'frozen_sha256': hashlib.sha256((self.root / 'author.log').read_bytes()).hexdigest(), 'evidence_file': str(self.root / 'review.md'), 'channel': 'google_flow', 'author_family': 'gpt'}
        receipt.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**self.delivery, task_kind='image', web_receipt=str(receipt))
        (self.root / 'review.md').write_text('VERDICT: PASS\nVISUAL-PASS\n', encoding='utf-8')
        self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind='image', web_receipt=str(receipt))['ok'])
        self.assertTrue(team_gate.check_delivery(**{**self.delivery, 'task_dir': self.root / '.'}, task_kind='image', web_receipt=str(receipt))['ok'])
        alias = self.root.parent / (self.root.name + '-alias')
        alias.symlink_to(self.root, target_is_directory=True)
        self.addCleanup(alias.unlink)
        self.assertTrue(team_gate.check_delivery(**{**self.delivery, 'task_dir': alias}, task_kind='image', web_receipt=str(receipt))['ok'])
        for channel in ('google_flow', 'chatgpt_web'):
            receipt.write_text(json.dumps({**data, 'channel': channel}))
            with self.subTest(channel=channel):
                self.assertTrue(team_gate.check_delivery(**self.delivery, task_kind='image', web_receipt=str(receipt))['ok'])
        for kind in ("image", "video"):
            receipt.write_text(json.dumps({**data, "author_family": "gemini"}))
            with self.assertRaises(ValueError):
                team_gate.check_delivery(**{**self.delivery, "author": "gemini_web", "reviewer": "deepseek"},
                                         task_kind=kind, web_receipt=str(receipt))
        for change in ({'channel': 'local_qwen_image'}, {'channel': 'gemini_web'}, {'channel': 'gemini_web_a'}, {'channel': 'gemini_web_b'},
                       {'task_id': 'old-task'}, {'frozen_file': str(self.root / 'review.md')},
                       {'frozen_sha256': '0' * 64}, {'author_family': 'other'}):
            receipt.write_text(json.dumps({**data, **change}))
            with self.subTest(change=change), self.assertRaises(ValueError):
                team_gate.check_delivery(**self.delivery, task_kind='image', web_receipt=str(receipt))
        with self.assertRaises(ValueError):
            team_gate.check_delivery(**self.delivery, task_kind='typo')

    def test_optional_thread_rejects_invalid_files(self):
        thread = self.root / "thread.md"
        thread.unlink()
        self.assertTrue(team_gate.check_delivery(**self._delivery_attempt(), verify_evidence=self.verify)["ok"])
        for target in ("missing", "review.md"):
            thread.symlink_to(self.root / target)
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "thread"):
                team_gate.check_delivery(**self.delivery, task_kind="code")
            thread.unlink()
        thread.touch()
        with self.assertRaisesRegex(ValueError, "thread"):
            team_gate.check_delivery(**self.delivery, task_kind="code")
        thread.unlink()
        thread.mkdir()
        with self.assertRaisesRegex(ValueError, "thread"):
            team_gate.check_delivery(**self.delivery, task_kind="code")

    def test_dispatch_and_visual_fallback(self):
        from cowork import gate
        self.assertEqual(gate.ALL_DISPATCH_CHANNELS, ["chatgpt_web", "google_flow", "local_cli"])
        for kind in gate.KINDS:
            visual = kind in ("image", "video")
            for channel in gate.ALL_DISPATCH_CHANNELS + ["gemini_web", "local_qwen_image"]:
                with self.subTest(kind=kind, channel=channel):
                    args = dict(task_kind=kind, channel=channel)
                    if channel in (gate.VISUAL_CHANNELS if visual else {"local_cli"}):
                        self.assertTrue(gate.check_dispatch(**args)["ok"])
                        for reason in gate.FALLBACK_REASONS if visual else ("auth_or_captcha",):
                            with self.assertRaises(ValueError):
                                gate.check_dispatch(**args, fallback_reason=reason)
                    else:
                        with self.assertRaises(ValueError):
                            gate.check_dispatch(**args)

    def test_delivery_requires_kind(self):
        for kind in (None, '', ' ', 42):
            with self.assertRaises(ValueError):
                team_gate.check_delivery(**self.delivery, task_kind=kind)
        with self.assertRaises(TypeError):
            team_gate.check_delivery(**self.delivery)

    def test_task_kind_config_matches_gate(self):
        from cowork import gate
        team = team_gate.load_team()
        self.assertEqual({kind for kinds in team['task_kinds'].values() for kind in kinds}, set(gate.KINDS))

    def test_pm_override_cli(self):
        for command in ('check-role', 'check-delivery'):
            args = [command, '--author', 'antigravity', '--reviewer', 'deepseek', '--pm', 'codex']
            if command == 'check-delivery':
                args += ['--task-kind', 'code', '--delivery-file', str(self.artifact), '--task-dir', str(self.root), '--author-log', str(self.root / 'author.log'), '--review-file', str(self.root / 'review.md')]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = gate_main(args)
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out.getvalue())['severity'], 'S2')
        with self.assertRaisesRegex(ValueError, 'pm does not match active PM'):
            team_gate.check_role('antigravity', 'deepseek', pm='codex')
        delivery = dict(self.delivery, author='antigravity', task_kind='code', pm='codex')
        with self.assertRaisesRegex(ValueError, 'pm does not match active PM'):
            team_gate.check_delivery(**delivery)
        with mock.patch.dict(os.environ, COWORK_ACTIVE_PM='codex'):
            with self.assertRaisesRegex(ValueError, 'paused'):
                team_gate.check_role('antigravity', 'deepseek', pm='codex')
            res = team_gate.check_role('agy_worker', 'deepseek', pm='codex')
            delivery = dict(self._delivery_attempt('agy_worker'), pm='codex')
            self.assertTrue(team_gate.check_delivery(**delivery, verify_evidence=self.verify)['ok'])
        self.assertTrue(res['ok'])
        self.assertEqual(res['pm'], 'codex')
        with self.assertRaises(ValueError):
            team_gate.check_role('claude', 'deepseek', pm='unknown_pm')

    def test_delivery_all_file_pairs_are_distinct(self):
        names = ('brief.md', 'thread.md', 'author.log', 'review.md')
        for i, first in enumerate(names):
            for second in names[i + 1:]:
                with self.subTest(first=first, second=second):
                    target = self.root / second
                    target.unlink()
                    os.link(self.root / first, target)
                    try:
                        with contextlib.redirect_stdout(io.StringIO()) as out:
                            code = gate_main(['check-delivery', '--task-kind', 'code', '--delivery-file', str(self.artifact), '--author', 'codex', '--reviewer', 'deepseek', '--task-dir', str(self.root), '--author-log', str(self.root / 'author.log'), '--review-file', str(self.root / 'review.md')])
                        self.assertEqual(code, 1)
                        self.assertEqual(json.loads(out.getvalue())['severity'], 'S2')
                    finally:
                        target.unlink()
                        target.write_text('evidence', encoding='utf-8')

    def test_delivery_platform_cli(self):
        (self.root / 'review.md').write_text('VERDICT: PASS\nVISUAL-PASS\n', encoding='utf-8')
        receipt = self.root / 'receipt.json'
        receipt.write_text(json.dumps({'task_id': self.root.name, 'frozen_file': str(self.root / 'author.log'), 'frozen_sha256': hashlib.sha256((self.root / 'author.log').read_bytes()).hexdigest(), 'evidence_file': str(self.root / 'review.md'), 'channel': 'chatgpt_web', 'author_family': 'gpt'}))
        args = ['check-delivery', '--author', 'codex', '--reviewer', 'deepseek', '--task-dir', str(self.root), '--author-log', str(self.root / 'author.log'), '--review-file', str(self.root / 'review.md'), '--task-kind', 'image', '--web-receipt', str(receipt)]
        for platform, expected in ((None, 0), ('generic', 0), ('blog', 0), ('social', 0), ('invalid', 1)):
            with self.subTest(platform=platform):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    code = gate_main(args + (['--platform', platform] if platform else []))
                self.assertEqual(code, expected, out.getvalue())
                self.assertEqual(json.loads(out.getvalue())['ok'], expected == 0)
                if expected:
                    self.assertEqual(json.loads(out.getvalue())['severity'], 'S2')

    def test_cli_s2_in_process(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = gate_main(['check-role', '--author', 'codex', '--reviewer', 'claude'])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())['severity'], 'S2')

    def test_manage_status_json(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(manage.main(['status', '--json']), 0)
        self.assertGreater(json.loads(out.getvalue())['member_count'], 0)

    def test_manage_check_json(self):
        from cowork import cli
        probe = unittest.FunctionTestCase(lambda: None)
        with mock.patch.object(cli, 'workspace_fingerprint', return_value=None), \
             mock.patch.object(cli.unittest.TestLoader, 'discover', side_effect=[unittest.TestSuite([probe]), unittest.TestSuite()]), \
             mock.patch.object(cli.unittest, 'TextTestRunner', wraps=unittest.TextTestRunner) as runner_type, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(manage.main(['check', '--json']), 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['tests']['runner'], 'unittest')
        self.assertEqual(payload['tests']['ran'], 1)
        self.assertEqual(payload['tests']['returncode'], 0)
        self.assertEqual(payload['tests']['output'], '')
        self.assertIsInstance(payload['duration_ms'], float)
        self.assertGreaterEqual(payload['duration_ms'], 0)
        self.assertEqual(runner_type.call_args.kwargs['verbosity'], 2)

    def test_manage_check_json_failure(self):
        from cowork import cli
        fake = unittest.TestResult()
        fake.testsRun = 1
        fake.failures.append((unittest.FunctionTestCase(lambda: None), 'failure'))
        with mock.patch.object(cli, 'workspace_fingerprint', return_value=None), \
             mock.patch.object(cli.unittest, 'TestLoader') as loader_type, \
             mock.patch.object(cli.unittest, 'TextTestRunner') as runner_type, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            loader_type.return_value.discover.return_value = unittest.TestSuite()
            runner_type.return_value.run.return_value = fake
            self.assertEqual(manage.main(['check', '--json']), 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['tests']['ran'], 1)
        self.assertEqual(payload['tests']['returncode'], 1)

    def test_manage_check_json_zero_tests_fails(self):
        from cowork import cli
        with mock.patch.object(cli, 'workspace_fingerprint', return_value=None), \
             mock.patch.object(cli.unittest, 'TestLoader') as loader_type, \
             mock.patch.object(cli.unittest, 'TextTestRunner') as runner_type, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            loader_type.return_value.discover.return_value = unittest.TestSuite()
            runner_type.return_value.run.return_value = unittest.TestResult()
            self.assertEqual(manage.main(['check', '--json']), 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['tests']['ran'], 0)
        self.assertEqual(payload['tests']['returncode'], 1)
        self.assertIn('ran 0 tests', payload['tests']['stderr'])

    def test_manage_check_json_skipped_tests_fail(self):
        from cowork import cli
        fake = unittest.TestResult()
        fake.testsRun = 1
        fake.skipped.append((unittest.FunctionTestCase(lambda: None), 'skipped'))
        with mock.patch.object(cli, 'workspace_fingerprint', return_value=None), \
             mock.patch.object(cli.unittest, 'TestLoader') as loader_type, \
             mock.patch.object(cli.unittest, 'TextTestRunner') as runner_type, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            loader_type.return_value.discover.return_value = unittest.TestSuite()
            runner_type.return_value.run.return_value = fake
            self.assertEqual(manage.main(['check', '--json']), 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['tests']['ran'], 1)
        self.assertEqual(payload['tests']['skipped'], 1)
        self.assertEqual(payload['tests']['returncode'], 1)
        self.assertIn('skipped tests are forbidden', payload['tests']['stderr'])


if __name__ == '__main__':
    unittest.main()
