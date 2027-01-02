"""Unit tests for the Code-First src/cowork kernel."""

from __future__ import annotations

import json
import io
import os
from contextlib import redirect_stdout
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import cowork
from cowork import cli, config, dispatch, gate
from tests._helpers import patch_unpaused_team


class ConfigTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.

    def test_invalid_task_kinds_cli_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'team.json'
            path.write_text(json.dumps(dict(config.load_team(), task_kinds=[])), encoding='utf-8')
            proc = subprocess.run([sys.executable, '-B', '-c', '''
import sys
from pathlib import Path
from cowork import config
config.TEAM_FILE = Path(sys.argv[1])
from cowork import cli, gate
sys.exit(cli.main(['status', '--json']))
''', str(path)], cwd=SRC, capture_output=True, text=True)
        self.assertNotIn('Traceback', proc.stderr + proc.stdout)
        self.assertEqual(proc.returncode, 1)
        error = json.loads(proc.stdout)
        self.assertIs(error['ok'], False)
        self.assertIn('task_kinds', error['reason'])

    def test_single_source_of_truth_loads(self):
        raw = json.loads(config.TEAM_FILE.read_text(encoding="utf-8"))
        team = config.load_team(config.TEAM_FILE)
        self.assertEqual(team["schema_version"], 2)
        self.assertNotIn("pm", team)
        self.assertNotIn("pm", raw)
        self.assertEqual(team["pm_by_main_cli"]["antigravity"], "antigravity")
        self.assertEqual(team["pm_by_main_cli"]["agy"], "agy_worker")
        self.assertEqual(team["pm_by_main_cli"]["deepseek"], "deepseek")
        self.assertIn("claude", team["members"])
        self.assertIn("deepseek", team["members"])
        self.assertEqual(config.resolve_member_id("claude_adb", team), "claude")
        self.assertEqual(config.resolve_member_id("codex_ro", team), "codex")
        with self.assertRaises(ValueError):
            config.resolve_member_id("nonexistent", team)

    def test_historical_ds_identity_and_family(self):
        team = config.load_team()
        self.assertNotIn("ds", team["pm_by_main_cli"])
        self.assertNotIn("aliases", team["members"]["deepseek"])
        with self.assertRaises(ValueError):
            config.resolve_member_id("ds", {"members": {}})
        self.assertEqual(config.resolve_member_id("ds"), "deepseek")
        self.assertEqual(gate.check_role("gemini_pi", "ds")["reviewer"], "deepseek")
        for author, reviewer in [("antigravity", "gemini_pi"), ("ds", "deepseek")]:
            with self.assertRaises(ValueError):
                gate.check_role(author, reviewer)

    def test_member_lists_and_alias_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "team.json"
            for field, member in (("aliases", "deepseek"), ("reviewer_families", "gemini_pi")):
                for value in (None, [], "alias", [" "], [1]):
                    with self.subTest(field=field, value=value):
                        team = config.load_team()
                        team["members"][member][field] = value
                        path.write_text(json.dumps(team))
                        with self.assertRaisesRegex(ValueError, field):
                            config.load_team(path)
            for aliases in (["deepseek"], ["openai_codex"], ["web", "web"]):
                with self.subTest(aliases=aliases):
                    team = config.load_team()
                    team["members"]["claude"]["aliases"] = aliases
                    path.write_text(json.dumps(team))
                    with self.assertRaisesRegex(ValueError, "duplicate"):
                        config.load_team(path)

    def test_gemini_reviewer_families(self):
        self.assertTrue(gate.check_role("gemini_pi", "codex_ro")["ok"])
        team = config.load_team()
        team["members"]["gemini_pi"]["reviewer_families"] = ["gpt"]
        with self.assertRaisesRegex(ValueError, "reviewer family"):
            gate.check_role("gemini_pi", "deepseek", team=team)

    def test_code_dispatch_local_only(self):
        self.assertTrue(gate.check_dispatch(task_kind="code", channel="local_cli")["ok"])
        for channel in ("google_flow", "chatgpt_web", "gemini_web", "local_qwen_image"):
            with self.subTest(channel=channel), self.assertRaises(ValueError):
                gate.check_dispatch(task_kind="code", channel=channel)

    def test_deepseek_author_required_except_research(self):
        with self.assertRaisesRegex(ValueError, "author"):
            dispatch.validate_deepseek_dispatch("task", task_kind="code", task_profile="development")
        dispatch.validate_deepseek_dispatch("task", task_kind="code", task_profile="development", author="codex")
        dispatch.validate_deepseek_dispatch("task", task_kind="research", task_profile="research")

    def test_official_deepseek_command(self):
        spec = dispatch._deepseek_spec(config.load_team())
        self.assertEqual(spec["executable"], "deepseek")
        self.assertEqual(spec["default_path"], "/usr/local/bin/deepseek")
        self.assertNotIn("fallback_executable", spec)
        command, _ = dispatch.build_deepseek_command(spec["default_path"], "low")
        self.assertEqual(command, [
            "/usr/local/bin/deepseek", "--profile", "headless", "--patch", str(config.DEEPSEEK_PATCH_DIR / "low.yml"),
            "--patch", str(config.DEEPSEEK_PATCH_DIR / "headless_slim.yml"),
            "--permission-mode", "read-only", "--json", "-",
        ])

    def test_doctor_requires_official_deepseek(self):
        for missing in (set(), {"deepseek"}, {"ego-browser"}):
            def resolve(name, **kwargs):
                self.assertNotEqual(name, "ds")
                return None if name in missing else name
            with self.subTest(missing=missing), patch.object(dispatch, "resolve_bin", side_effect=resolve), \
                 patch.object(cli, "_http_mcp_health", return_value={"ok": True}):
                result = cli.doctor()
                self.assertNotIn("ds", result["binaries"])
                self.assertNotIn("ds", result["required_binaries"])
                self.assertEqual(result["required_binaries"]["deepseek"], None if "deepseek" in missing else "deepseek")
                self.assertEqual(result["ok"], not missing)

    def test_deepseek_patches_present(self):
        for level in ("off", "low", "high", "max"):
            self.assertTrue((config.DEEPSEEK_PATCH_DIR / f"{level}.yml").is_file())

    def test_load_team_cache_returns_copies_and_invalidates_on_file_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'team.json'
            original = config.load_team()
            path.write_text(json.dumps(original), encoding='utf-8')
            real_load = json.load
            with patch.object(config.json, 'load', wraps=real_load) as read_json:
                first = config.load_team(path)
                first['members']['claude']['name'] = 'caller mutation'
                second = config.load_team(path)
                self.assertNotEqual(second['members']['claude']['name'], 'caller mutation')
                self.assertEqual(read_json.call_count, 1)

                changed = dict(original)
                changed['schema_version'] = 123
                path.write_text(json.dumps(changed), encoding='utf-8')
                third = config.load_team(path)
                self.assertEqual(third['schema_version'], 123)
                self.assertEqual(read_json.call_count, 2)


    def test_default_config_has_no_retired_pools(self):
        self.assertNotIn("pools", config.load_team())
        self.assertEqual(cli.status()["locks"], {})



class DeliveryVerificationTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.task_dir = Path(scratch.name)
        for name in ('brief.md', 'thread.md', 'author.log', 'review.md'):
            (self.task_dir / name).write_text(name, encoding='utf-8')
        (self.task_dir / 'review.md').write_text('VERDICT: PASS')
        self.receipt = self.task_dir / 'verify.json'
        self.trace = self.task_dir / 'trace.txt'
        self.trace.write_text('actual response = 42\n', encoding='utf-8')
        (self.task_dir / 'result.py').write_text('value = 1', encoding='utf-8')
        self.delivery = dict(task_dir=self.task_dir, task_kind='code', author='codex', reviewer='deepseek',
                             delivery_files=self.task_dir / 'result.py',
                             author_log=self.task_dir / 'author.log', review_file=self.task_dir / 'review.md')

    def test_verification_is_optional_for_non_code(self):
        self.receipt.write_text('{"ok": false}', encoding='utf-8')
        for kind in ('research', 'writing'):
            with self.subTest(kind=kind):
                self.assertTrue(gate.check_delivery(**{**self.delivery, 'task_kind': kind})['ok'])

    def test_code_and_script_require_verification_evidence(self):
        for kind in ('code', 'script'):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, 'verification evidence'):
                gate.check_delivery(**{**self.delivery, 'task_kind': kind})

    def test_untrusted_verification_shapes_are_rejected(self):
        for data in (
            {'ok': True, 'tests': {'ran': 1, 'returncode': 0, 'skipped': 0}},
            {'tests': {'ran': 2, 'returncode': 0}},
            {'tests': {'ok': True, 'ran': 1, 'returncode': 0}},
            {'ok': True, 'behavior': {'action': 'read result', 'expected': '42', 'actual': '42',
                                      'evidence_file': self.trace.name}},
        ):
            with self.subTest(data=data):
                self.receipt.write_text(json.dumps(data), encoding='utf-8')
                with self.assertRaisesRegex(gate.GateInputError, 'trusted check'):
                    gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_rejects_ok_true_with_failed_tests(self):
        self.receipt.write_text(json.dumps({'ok': True, 'tests': {'returncode': 1}}), encoding='utf-8')
        with self.assertRaisesRegex(gate.GateInputError, 'trusted check'):
            gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_rejects_ok_false_with_passing_tests(self):
        self.receipt.write_text(json.dumps({'ok': False, 'tests': {'ran': 1, 'returncode': 0}}), encoding='utf-8')
        with self.assertRaisesRegex(gate.GateInputError, 'trusted check'):
            gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_rejects_top_zero_rc_with_failed_tests(self):
        self.receipt.write_text(json.dumps({'returncode': 0, 'tests': {'ran': 1, 'returncode': 2}}), encoding='utf-8')
        with self.assertRaisesRegex(gate.GateInputError, 'trusted check'):
            gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_rejects_invalid_verification_files(self):
        for path in ('', self.receipt, self.task_dir):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'verification evidence'):
                gate.check_delivery(**self.delivery, verify_evidence=path)
        for content in (b'', b'{', b'[]', b'\xff', b'[' * 10000 + b']' * 10000):
            self.receipt.write_bytes(content)
            with self.subTest(content=content[:16]), self.assertRaisesRegex(ValueError, 'verification evidence'):
                gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_rejects_verification_without_pass_signal(self):
        for data in ({}, {'ok': False}, {'ok': 1}, {'tests': {'returncode': 1}},
                     {'tests': {'returncode': False}}, {'tests': {'returncode': 0.0}},
                     {'tests': [0]}, {'returncode': '0'}, {'returncode': 1},
                     {'returncode': False}, {'returncode': 0.0}, {'ok': True},
                     {'tests': {'ran': 0, 'returncode': 0}},
                     {'tests': {'ran': 1, 'returncode': 0, 'skipped': 1}},
                     {'tests': {'ran': 1, 'returncode': 0, 'skipped': '0'}},
                     {'tests': {'ran': True, 'returncode': 0}},
                     {'tests': {'ran': 1}}, {'ok': True, 'tests': [0]},
                     {'ok': True, 'tests': {'ok': 1, 'ran': 1, 'returncode': 0}},
                     {'ok': True, 'tests': {'ok': False, 'ran': 1, 'returncode': 0}},
                     {'ok': True, 'behavior': {'action': 'x', 'expected': '42', 'actual': '43',
                                               'evidence_file': self.trace.name}},
                     {'ok': True, 'behavior': {'action': 'x', 'expected': '42', 'actual': '42',
                                               'evidence_file': 'missing.txt'}},
                     {'ok': True, 'behavior': {'action': '', 'expected': '42', 'actual': '42',
                                               'evidence_file': self.trace.name}},
                     {'returncode': 0, 'behavior': {'action': 'x', 'expected': '42', 'actual': '42',
                                                    'evidence_file': self.trace.name}}):
            with self.subTest(data=data):
                self.receipt.write_text(json.dumps(data), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'verification evidence'):
                    gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_behavior_evidence_requires_independent_trace(self):
        base = {'action': 'read result', 'expected': '42', 'actual': '42', 'evidence_file': self.trace.name}
        for change in (
            {'action': ''}, {'expected': ''}, {'actual': ''}, {'evidence_file': ''},
            {'evidence_file': self.receipt.name},
            {'evidence_file': str(self.task_dir / 'brief.md')},
            {'evidence_file': str(self.task_dir / 'author.log')},
            {'evidence_file': str(self.task_dir / 'review.md')},
            {'evidence_file': str(self.task_dir / 'result.py')},
            {'evidence_file': 'missing.txt'},
        ):
            self.receipt.write_text(json.dumps({'ok': True, 'behavior': {**base, **change}}), encoding='utf-8')
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'verification evidence'):
                gate.check_delivery(**self.delivery, verify_evidence=self.receipt)
        for change in ({'actual': '43'}, {'actual': '55', 'expected': '55'}):
            self.receipt.write_text(json.dumps({'ok': True, 'behavior': {**base, **change}}), encoding='utf-8')
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'verification evidence'):
                gate.check_delivery(**self.delivery, verify_evidence=self.receipt)
        self.trace.unlink()
        self.trace.symlink_to(self.task_dir / 'author.log')
        self.receipt.write_text(json.dumps({'ok': True, 'behavior': base}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'verification evidence'):
            gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_exact_observation_is_not_execution(self):
        cases = (
            ('42\n', '42', '42'),
            ('prefix\n  42  \nsuffix\n', '42', '42'),
            ('actual response = 42\n', '42', '42'),
            ('actual response = 42\n', '42', ' 42 '),
            ('actual: 42\n', '42', '42'),
            ('实见：42\n', '42', '42'),
            ('ok\n', 'ok', 'ok'),
            ('actual response = 42\n', '4', '4'),
            ('resp=42\n', '4', '4'),
            ('not ok\n', 'ok', 'ok'),
            ('expected: 42\n', '42', '42'),
        )
        for trace_text, expected, actual in cases:
            self.trace.write_text(trace_text, encoding='utf-8')
            payload = {'ok': True, 'behavior': {'action': 'read result', 'expected': expected,
                                                'actual': actual, 'evidence_file': self.trace.name}}
            self.receipt.write_text(json.dumps(payload), encoding='utf-8')
            with self.subTest(trace=trace_text, actual=actual):
                with self.assertRaisesRegex(gate.GateInputError, 'trusted check'):
                    gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_tests_and_behavior_cannot_attest_each_other(self):
        valid = {'ran': 2, 'returncode': 0, 'skipped': 0}
        behavior = {'action': 'read result', 'expected': '42', 'actual': '42', 'evidence_file': self.trace.name}
        self.receipt.write_text(json.dumps({'ok': True, 'tests': valid, 'behavior': behavior}), encoding='utf-8')
        with self.assertRaisesRegex(gate.GateInputError, 'trusted check'):
            gate.check_delivery(**self.delivery, verify_evidence=self.receipt)
        for change in (
            {'actual': '43'},
            {'ok': False},
            {'returncode': 1},
        ):
            payload = {'ok': True, 'tests': valid, 'behavior': {**behavior, **change}}
            self.receipt.write_text(json.dumps(payload), encoding='utf-8')
            with self.subTest(change=change, exc=ValueError):
                with self.assertRaisesRegex(ValueError, 'verification evidence'):
                    gate.check_delivery(**self.delivery, verify_evidence=self.receipt)
        for change in (
            {'behavior': None},
            {'behavior': {}},
            {'behavior': {**behavior, 'actual': ''}},
            {'behavior': {**behavior, 'evidence_file': 'missing.txt'}},
        ):
            payload = {'ok': True, 'tests': valid, **change}
            self.receipt.write_text(json.dumps(payload), encoding='utf-8')
            with self.subTest(change=change, exc=gate.GateInputError):
                with self.assertRaises(gate.GateInputError):
                    gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_behavior_trace_rejects_linked_ancestors_and_link_errors(self):
        real_dir = self.task_dir / 'real'
        real_dir.mkdir()
        trace = real_dir / 'trace.txt'
        trace.write_text('actual response = 42\n', encoding='utf-8')
        linked_dir = self.task_dir / 'linked'
        linked_dir.symlink_to(real_dir)
        payload = {'ok': True, 'behavior': {'action': 'read result', 'expected': '42', 'actual': '42',
                                            'evidence_file': str(linked_dir / 'trace.txt')}}
        self.receipt.write_text(json.dumps(payload), encoding='utf-8')
        with self.assertRaises(gate.GateInputError):
            gate.check_delivery(**self.delivery, verify_evidence=self.receipt)
        payload['behavior']['evidence_file'] = str(trace)
        self.receipt.write_text(json.dumps(payload), encoding='utf-8')
        with patch('cowork.annotation_guard._linked', side_effect=OSError('boom')):
            with self.assertRaises(gate.GateInputError):
                gate.check_delivery(**self.delivery, verify_evidence=self.receipt)

    def test_rejects_symlink_to_passing_verification(self):
        self.receipt.write_text('{"ok": true, "tests": {"ran": 1, "returncode": 0}}', encoding='utf-8')
        link = self.task_dir / 'link.json'
        link.symlink_to(self.receipt)
        with self.assertRaisesRegex(ValueError, 'verification evidence'):
            gate.check_delivery(**self.delivery, verify_evidence=link)

    def test_delivery_cli_rejects_self_report_and_hints_on_failure(self):
        args = ['gate', 'check-delivery', '--verify-evidence', str(self.receipt)]
        for key, value in self.delivery.items():
            args.extend(['--delivery-file' if key == 'delivery_files' else '--' + key.replace('_', '-'), str(value)])
        self.receipt.write_text('{"tests": {"ran": 1, "returncode": 0}}', encoding='utf-8')
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(args), 1)
        self.assertIn('trusted check', json.loads(output.getvalue())['reason'])
        self.receipt.write_text('{"tests": {"ran": 1, "returncode": 1}}', encoding='utf-8')
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(args), 1)
        result = json.loads(output.getvalue())
        self.assertFalse(result['ok'])
        self.assertIn('verification evidence', result['reason'])
        self.assertIn('--verify-evidence', result['hint'])


class NewFeatureTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.

    def test_gate_error_hints(self):
        pm = config.load_team()['pm']
        pm_reviewer = 'codex' if pm == 'deepseek' else 'deepseek'
        cases = [(['check-role', '--author', 'codex', '--reviewer', 'claude'], 'same-family'),
                 (['check-role', '--author', pm, '--reviewer', pm_reviewer], 'PM author'),
                 (['check-role', '--author', 'missing', '--reviewer', 'deepseek'], 'known members'),
                 (['check-review', '--task-kind', 'image', '--author-family', 'gpt', '--reviewer-family', 'deepseek'], 'Web-first'),
                 (['check-dispatch', '--task-kind', 'image', '--channel', 'local_qwen_image', '--fallback-reason', 'quota_exhausted'], 'invalid choice'),
                 (['check-dispatch', '--task-kind', 'code', '--channel', 'local_cli', '--fallback-reason', 'auth_or_captcha'], 'authentication'),
                 (['check-dispatch', '--task-kind', 'invalid', '--channel', 'local_cli'], 'invalid choice')]
        for args, reason in cases:
            with self.subTest(args=args), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.gate_main(args), 1)
                data = json.loads(output.getvalue())
                self.assertFalse(data['ok'])
                self.assertEqual(data['severity'], 'S2')
                self.assertIn(reason, data['reason'])
                self.assertTrue(data['hint'])


class ScopedDispatchTests(unittest.TestCase):
    def test_options_and_base_separator(self):
        cmd, _ = dispatch.build_cli_command('claude', 'prompt', '/fake', task_profile="development", add_dirs=['~/one', Path('/tmp/two')], allowed_tools=['Read', 'Bash(git:*)'])
        self.assertEqual(cmd[-8:], ['--add-dir', str(Path.home() / 'one'), '--add-dir', '/tmp/two', '--allowedTools', 'Read,Bash(git:*)', '--', 'prompt'])
        cmd, _ = dispatch.build_cli_command('claude_adb', 'prompt', '/fake', task_profile="development")
        self.assertIn('--allowedTools', cmd)
        self.assertEqual(cmd[-2:], ['--', 'prompt'])
        cmd, _ = dispatch.build_cli_command('claude', 'prompt', '/fake', task_profile="development", add_dirs=['/tmp'])
        self.assertEqual(cmd[-4:], ['--add-dir', '/tmp', '--', 'prompt'])

    def test_validation(self):
        for member, kwargs in [('claude_adb', {'allowed_tools': ['Read']}), ('codex_ro', {'add_dirs': ['/tmp']}), ('codex_rw', {'allowed_tools': ['Read']})]:
            with self.subTest(member=member), self.assertRaises(ValueError):
                dispatch.build_cli_command(member, 'p', '/fake', task_profile="development", **kwargs)
        for name in ('add_dirs', 'allowed_tools'):
            for value in ('', ' ', '-bad', '  -bad', 'a\nb', 'a\x7fb'):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    dispatch.build_cli_command('claude', 'p', '/fake', task_profile="development", **{name: [value]})
            with self.assertRaises(ValueError):
                dispatch.build_cli_command('claude', 'p', '/fake', task_profile="development", **{name: 'Read'})
        dispatch.build_cli_command('codex_ro', 'p', '/fake', task_profile="development", add_dirs=[], allowed_tools=[])



class DispatchGateIntegrationTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, headless=True, pm="deepseek")  # Codex is a worker in this scenario.
        self.quota_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.quota_temp.cleanup)
        patcher = patch.object(dispatch.quota, "COOLDOWN_FILE", Path(self.quota_temp.name) / "quota.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch.object(dispatch.subprocess, "run")
    def test_dispatch_blocks_same_family_and_pm_before_spawn(self, run_mock):
        err_missing_kind = dispatch.dispatch_cli("claude", "hello", reviewer="deepseek", task_profile="development")
        self.assertIn("task_kind", err_missing_kind)

        err_missing_reviewer = dispatch.dispatch_cli("codex_rw", "hello", task_kind="code", task_profile="development")
        self.assertIn("reviewer", err_missing_reviewer)

        err_same = dispatch.dispatch_cli("codex_rw", "hello", reviewer="claude", task_kind="code", task_profile="development")
        self.assertTrue(err_same.startswith("[ERROR]"))
        self.assertIn("same-family", err_same)

        pm = config.load_team()["pm"]
        pm_code_member = "deepseek_rw" if pm == "deepseek" else pm
        pm_research_member = "deepseek_ro" if pm == "deepseek" else pm
        pm_reviewer = "codex" if pm == "deepseek" else "deepseek"

        err_pm = dispatch.dispatch_cli(pm_code_member, "hello", reviewer=pm_reviewer, task_kind="code")
        self.assertTrue(err_pm.startswith("[ERROR]"))
        self.assertIn("PM author", err_pm)

        err_pm_research = dispatch.dispatch_cli(pm_research_member, "hello", task_kind="research")
        self.assertTrue(err_pm_research.startswith("[ERROR]"))
        self.assertIn("PM author", err_pm_research)

        err_web = dispatch.dispatch_cli("codex_rw", "hello", reviewer="deepseek", task_kind="image", task_profile="research")
        self.assertTrue(err_web.startswith("[ERROR]"))
        self.assertIn("image requires google_flow or chatgpt_web", err_web)

        run_mock.assert_not_called()

    def test_dispatch_allows_text_without_web_evidence(self):
        completed = Mock(returncode=0, stdout="ok")
        with patch.object(dispatch, "resolve_bin", return_value="/fake/agy"), patch.object(
            dispatch.subprocess, "run", return_value=completed
        ) as run_mock:
            for kind in ("research", "planning", "writing", "doc_review", "second_opinion"):
                self.assertEqual(dispatch.dispatch_cli("agy_ro", "text", reviewer="deepseek", task_kind=kind, task_profile="research", terminal=False), "ok")
        self.assertEqual(run_mock.call_count, 5)

    def test_dispatch_allows_valid_role_and_code_kind(self):
        completed = Mock(returncode=0, stdout="ok")
        with patch.object(dispatch, "resolve_bin", return_value="/fake/codex"), patch.object(
            dispatch.subprocess, "run", return_value=completed
        ) as run_mock:
            out = dispatch.dispatch_cli("codex_rw", "implement feature", reviewer="deepseek", task_kind="code", task_profile="development", terminal=False)
        self.assertEqual(out, "ok")
        run_mock.assert_called_once()

    def test_pm_custom_fallback_reason_does_not_conflict_with_channel_fallback_enum(self):
        final = json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "deepseek ok"})
        with tempfile.TemporaryDirectory() as tmp:
            ev = Path(tmp) / "fallback.md"
            ev.write_text("claude 60s timeout", encoding="utf-8")
            with patch.dict(os.environ, {"COWORK_ACTIVE_PM": "claude"}), \
                 patch.object(dispatch, "resolve_bin", return_value="/fake/bin"), \
                 patch.object(dispatch.subprocess, "run", side_effect=[
                     Mock(returncode=0, stdout="agy ok"),
                     Mock(returncode=0, stdout=final),
                 ]) as run_mock:
                blocked_self = dispatch.dispatch_cli(
                    "claude", "task", reviewer="deepseek", task_kind="code",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    terminal=False,
                )
                self.assertIn("PM self-CLI dispatch is blocked", blocked_self)
                cli_out = dispatch.dispatch_cli(
                    "claude", "task", reviewer="deepseek", task_kind="code",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    allow_self_cli=True,
                    terminal=False,
                )
                deepseek_out = dispatch.dispatch_deepseek(
                    "review task", author="agy_worker", task_kind="code", task_profile="development",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    terminal=False,
                )
                self.assertEqual(cli_out, "agy ok")
                self.assertEqual(deepseek_out, "deepseek ok")
                self.assertEqual(run_mock.call_count, 2)

                bad_channel = dispatch.dispatch_cli(
                    "agy_rw", "task", reviewer="deepseek", task_kind="code", task_profile="development",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    channel_fallback_reason="not_a_valid_enum",
                    allow_self_cli=True,
                    terminal=False,
                )
                auth_blocked = dispatch.dispatch_deepseek(
                    "review task", author="codex", task_kind="code", task_profile="development",
                    fallback_reason="auth_or_captcha",
                    terminal=False,
                )
                auth_override_cli = dispatch.dispatch_cli(
                    "agy_rw", "task", reviewer="deepseek", task_kind="code", task_profile="development",
                    fallback_reason="auth_or_captcha", channel_fallback_reason="quota_exhausted",
                    terminal=False,
                )
                auth_override_deepseek = dispatch.dispatch_deepseek(
                    "review task", author="codex", task_kind="code", task_profile="development",
                    fallback_reason="auth_or_captcha", channel_fallback_reason="quota_exhausted",
                    terminal=False,
                )
                auth_in_channel = dispatch.dispatch_cli(
                    "agy_rw", "task", reviewer="deepseek", task_kind="code", task_profile="development",
                    fallback_reason="claude_sync_mcp_60s_timeout", fallback_evidence=str(ev),
                    channel_fallback_reason="auth_or_captcha",
                    allow_self_cli=True,
                    terminal=False,
                )
                self.assertIn("unknown fallback reason", bad_channel)
                self.assertIn("authentication or captcha", auth_blocked)
                self.assertIn("authentication or captcha", auth_override_cli)
                self.assertIn("authentication or captcha", auth_override_deepseek)
                self.assertIn("authentication or captcha", auth_in_channel)
                self.assertEqual(run_mock.call_count, 2)



class CliTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self)

    def test_version_and_english_help(self):
        import re

        def output(*args):
            stream = io.StringIO()
            with redirect_stdout(stream), self.assertRaises(SystemExit) as exit_info:
                cli.main(list(args))
            self.assertEqual(exit_info.exception.code, 0, args)
            return stream.getvalue()

        for flag in ("--version", "-V"):
            with self.subTest(flag=flag):
                self.assertEqual(output(flag).strip(), f"cowork {cowork.__version__}")

        forbidden = r"[　-〿一-鿿＀-￯]"
        commands = (
            "queue", "pm", "run", "accept", "init", "status", "check", "doctor", "git-preflight", "guide",
            "taxonomy", "budget", "route", "ui", "cleanup", "gate", "quota",
            "member", "sessions", "pill", "monitor", "resume", "watch", "pack-context",
        )
        subcommands = {
            "pm": ("start", "board", "reject", "export-thread", "run", "dispatch", "decide", "finish"),
            "gate": ("check-counterexamples", "pre-review", "check-role", "check-delivery", "check-dispatch", "check-review", "check-skip"),
            "quota": ("status", "set", "clear", "low", "clear-low", "mode", "clear-mode", "pause", "resume", "toggle"),
            "member": ("off", "disable", "pause", "on", "enable", "resume", "toggle", "status"),
            "sessions": ("claim", "status", "usage", "tasks"),
            "pill": ("start", "stop", "status", "restart", "build", "autostart"),
        }
        for columns in ("40", "140"):
            with self.subTest(columns=columns), patch.dict(os.environ, {"COLUMNS": columns}):
                help_text = output("--help")
                self.assertNotRegex(help_text, forbidden)
                self.assertIn("Setup and checks", help_text)
                command_table = help_text.split("Setup and checks", 1)[0]
                for command in commands:
                    self.assertRegex(command_table, rf"(?m)^    {re.escape(command)}(?:  |$)")
                for fragment in ("mode|clear-mode", "pm decide", "--bind"):
                    self.assertIn(fragment, help_text)

        for command in commands:
            with self.subTest(command=command):
                self.assertNotRegex(output(command, "--help"), forbidden)
            for subcommand in subcommands.get(command, ()):
                with self.subTest(command=command, subcommand=subcommand):
                    self.assertNotRegex(output(command, subcommand, "--help"), forbidden)

    def test_real_manage_status_json_entrypoint(self):
        proc = subprocess.run([sys.executable, '-B', str(ROOT / 'manage.py'), 'status', '--json'],
                              cwd=ROOT, capture_output=True, text=True, timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload['ok'])
        self.assertGreater(payload['member_count'], 0)

    def test_manage_status_and_doctor(self):
        self.assertTrue(cli.status()["ok"])
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "STATE_DIR", Path(tmp)), \
             patch.object(cli, "status", return_value={"databases": {}, "pm": "claude"}), \
             patch("cowork.mcp_server.probe_http_mcp") as probe:
            doc = cli.doctor()
            self.assertIn("python", doc)
            self.assertIn("required_binaries", doc)
            with patch.object(cli.dispatch, "probe_team", return_value={"binaries": {"claude": None, "codex": "/bin/codex", "deepseek": "/bin/deepseek"}}):
                self.assertFalse(cli.doctor()["ok"])
            probe.assert_not_called()

    @patch.dict("os.environ", COWORK_MCP_PID_FILE="")
    def test_doctor_http_mcp_health(self):
        binaries = dict.fromkeys(("agy", "claude", "codex", "deepseek", "ego-browser"), "/bin/test")
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "STATE_DIR", Path(tmp)), \
             patch.object(cli, "status", return_value={"databases": {}, "pm": "claude"}), \
             patch.object(cli.dispatch, "probe_team", return_value={"binaries": binaries}), \
             patch.object(cli.os, "kill") as alive, patch("cowork.mcp_server.probe_http_mcp") as probe:
            path = Path(tmp) / "cowork_http_mcp.pid"
            for raw in (None, "invalid", "0", "-1"):
                if raw is not None:
                    path.write_text(raw)
                doc = cli.doctor()
                self.assertTrue(doc["ok"])
                self.assertEqual(doc["mcp_http"], dict(running=False, pid=None, ok=True, stale=False))
            alive.assert_not_called()
            path.write_text("12345\n")
            alive.side_effect = ProcessLookupError
            self.assertTrue(cli.doctor()["ok"])
            probe.assert_not_called()
            alive.side_effect = None
            probe.return_value = {"ok": True, "runtime": {"stale": False}}
            self.assertTrue(cli.doctor()["ok"])
            probe.assert_called_once_with("http://127.0.0.1:8765/mcp", expected_pid=12345)
            custom = Path(tmp) / 'custom.pid'
            custom.write_text('321')
            with patch.dict(cli.os.environ, COWORK_MCP_HOST='localhost', COWORK_MCP_PORT='9876',
                            COWORK_MCP_PATH='/custom', COWORK_MCP_PID_FILE=str(custom)):
                self.assertTrue(cli.doctor()['ok'])
                probe.assert_called_with('http://localhost:9876/custom', expected_pid=321)
                with patch.dict(binaries, codex=None):
                    self.assertFalse(cli.doctor()['ok'])
            probe.return_value = {"ok": False, "runtime": {"stale": True}, "errors": ["drift"]}
            doc = cli.doctor()
            self.assertFalse(doc["ok"])
            self.assertTrue(doc["mcp_http"]["running"])
            self.assertTrue(doc["mcp_http"]["stale"])
            probe.side_effect = OSError("offline")
            doc = cli.doctor()
            self.assertFalse(doc["ok"])
            self.assertIn("offline", doc["mcp_http"]["errors"][0])

    def test_syntax_audit_skips_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "ROOT", Path(tmp)):
            tools = Path(tmp) / "tools"
            tools.mkdir()
            (tools / "valid.py").write_text("pass")
            target = Path(tmp) / "archived.py"
            target.write_text("def invalid(")
            (tools / "legacy.py").symlink_to(target)
            self.assertEqual(cli.syntax_audit(), {"ok": True, "checked": 1, "errors": []})

    @patch.dict(cli.os.environ, COWORK_ACTIVE_PM='codex')
    def test_runtime_pm_override_in_check_role(self):
        with self.assertRaisesRegex(ValueError, "paused"):
            gate.check_role("antigravity", "deepseek", pm="codex")
        res = gate.check_role("agy_worker", "deepseek", pm="codex")
        self.assertTrue(res["ok"])
        self.assertEqual(res["pm"], "codex")
        with self.assertRaisesRegex(ValueError, "PM author"):
            gate.check_role("codex", "deepseek", pm="codex")

        self.assertIn('PM author', dispatch.dispatch_cli('codex_rw', 'test', reviewer='deepseek', task_kind='code'))
        for invalid in ('', 'unknown'):
            with patch.dict(cli.os.environ, COWORK_ACTIVE_PM=invalid), self.assertRaises(ValueError):
                gate.check_role('claude', 'deepseek')

    def test_invalid_team_settings(self):
        from cowork.config import load_team
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'team.json'
            for field, value in [('task_kinds', []), ('task_kinds', {}), ('task_kinds', {'code': [5]}),
                                 ('effort_levels', []), ('effort_levels', ['high', '']), ('default_effort', 'bogus'),
                                 ('members', ['missing']), ('prefix_kinds', ['missing']), ('exempt_prompts', 5)]:
                team = load_team()
                if field == 'task_kinds':
                    team[field] = value
                elif 'effort' in field:
                    team['members']['claude']['cli'][field] = value
                else:
                    prefix = team['dispatch_prompts']['complex_task_prefix']
                    prefix['task_kinds' if field == 'prefix_kinds' else field] = value
                path.write_text(json.dumps(team))
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    load_team(path)

    def test_status_check_doctor_exception_hints(self):
        for cmd, next_step in (('status', 'config/team.json'), ('check', 'unittest'),
                               ('doctor', 'config/deepseek_patches/')):
            with self.subTest(cmd=cmd), patch.object(cli, cmd, side_effect=OSError('cannot read')):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main([cmd, '--json']), 1)
                result = json.loads(output.getvalue())
                self.assertFalse(result['ok'])
                self.assertEqual(result['reason'], 'cannot read')
                self.assertIn(next_step, result['hint'])

    def test_guide_command_json_and_text(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['guide', '--json']), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['guide']['sections'])
        self.assertIn(payload['team']['pm'], payload['team']['members'])
        self.assertIn('claude', payload['team']['members'])
        registry = payload['project_registry']
        self.assertTrue(registry['error'] is not None or registry['projects'])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['guide']), 0)
        text = output.getvalue()
        self.assertIn('成员与可用性', text)
        self.assertIn('项目索引', text)
        self.assertIn('claude', text)

    def test_guide_slim_budget_and_skill_refs(self):
        import re

        guide_path = config.GUIDE_FILE
        raw = guide_path.read_bytes()
        self.assertLessEqual(len(raw), 6656, f"guide.json exceeded 6.5 KB slim budget: {len(raw)} bytes")
        text = raw.decode('utf-8')
        data = json.loads(text)
        for key in ('schema_version', 'sections', 'team_notes', 'commands', 'projects'):
            self.assertIn(key, data)
        refs = re.findall(r'\.agents/skills/[A-Za-z0-9_./-]+\.md', text)
        self.assertTrue(refs)
        for rel in refs:
            target = config.ROOT / rel
            self.assertTrue(target.is_file(), f"dangling skill ref in guide.json: {rel}")
        for required in (
            '.agents/skills/cowork-visual-channels/SKILL.md',
            '.agents/skills/cowork-session-ops/SKILL.md',
            '.agents/skills/code-first-ops/references/dispatch-and-gate-pitfalls.md',
        ):
            self.assertIn(required, refs)
        for skill_rel in (
            '.agents/skills/cowork-visual-channels/SKILL.md',
            '.agents/skills/cowork-session-ops/SKILL.md',
        ):
            content = (config.ROOT / skill_rel).read_text(encoding='utf-8')
            self.assertTrue(content.startswith('---\nname: '), skill_rel)
            self.assertIn('\ndescription:', content)
        team = config.load_team()
        visual_skill = (config.ROOT / '.agents/skills/cowork-visual-channels/SKILL.md').read_text(encoding='utf-8')
        self.assertEqual(team['channel_routing']['image'][0], 'chatgpt_web')
        self.assertEqual(team['channel_routing']['video'][0], 'google_flow')
        cw = team['members']['chatgpt_web']['web']
        gf = team['members']['google_flow']['web']
        self.assertIn(f"默认 `{cw['default_model']}` / `{cw['default_effort']}`、`fast_mode={str(cw['fast_mode']).lower()}`", visual_skill)
        ic = cw['task_profiles']['image_complex']
        idraft = cw['task_profiles']['image_draft']
        vf = cw['task_profiles']['video_fallback']
        self.assertIn(f"`image_complex` 为 `{ic['model']}` / `{ic['effort']}`", visual_skill)
        self.assertIn(f"`image_draft` 为 `{idraft['model']}` / `{idraft['effort']}`", visual_skill)
        self.assertIn(f"`video_fallback` 为 `{vf['model']}` / `{vf['effort']}`", visual_skill)
        self.assertIn(f"生图默认 `{gf['model_by_task_kind']['image']}` / `{gf['effort_by_task_kind']['image']}`、`fast_mode={str(gf['fast_mode']).lower()}`", visual_skill)
        self.assertIn(f"视频默认 `{gf['model_by_task_kind']['video']}` / `{gf['effort_by_task_kind']['video']}`、`fast_mode={str(gf['fast_mode']).lower()}`", visual_skill)
        scripts = team['policies'].get('visual_channel_scripts') or {}
        if 'chatgpt_web' in scripts:
            self.assertIn(scripts['chatgpt_web'], visual_skill)
        if 'google_flow' in scripts:
            self.assertIn(scripts['google_flow'], visual_skill)

    def test_load_guide_rejects_invalid_shapes(self):
        from cowork.config import load_guide
        good = {'sections': [{'title': '规则', 'items': ['一条规则']}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'guide.json'
            for bad in (
                {'sections': []},
                {'sections': [{'title': '规则', 'items': []}]},
                {**good, 'priority': 'bad'},
                {**good, 'commands': ['ok', 5]},
                {**good, 'team_notes': {'dispatch': 'bad'}},
                {**good, 'projects': {'registry': ''}},
            ):
                path.write_text(json.dumps(bad))
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    load_guide(path)
            path.write_text(json.dumps(good))
            self.assertEqual(load_guide(path), good)

    def test_syntax_audit_passes(self):
        res = cli.syntax_audit()
        self.assertTrue(res["ok"], res["errors"])
        self.assertGreater(res["checked"], 10)



class HardeningTests(unittest.TestCase):

    def setUp(self):
        patch_unpaused_team(self, pm="deepseek")  # Codex is a worker in this scenario.

    def test_symlink_loop_json_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            loop = Path(tmp) / 'loop'
            loop.symlink_to(loop)
            for entry, args in ((cli.main, ['status', '--json']), (cli.gate_main, ['check-role', '--author', 'claude', '--reviewer', 'deepseek'])):
                out = io.StringIO()
                with patch.object(config, 'TEAM_FILE', loop), redirect_stdout(out):
                    self.assertEqual(entry(args), 1)
                self.assertFalse(json.loads(out.getvalue())['ok'])

    def test_fingerprint_evidence_changed_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('brief.md', 'thread.md', 'author', 'review'):
                (root / name).write_text(name)
            (root / 'review').write_text('VERDICT: PASS')
            tracked = root / 'tracked'; tracked.write_text('one')
            (root / 'src').mkdir()
            untracked_src = root / 'src' / 'new_mod.py'; untracked_src.write_text('v1')
            def fake_git(args, **kwargs):
                self.assertIn('--porcelain=v2', args)
                self.assertIn('-z', args)
                self.assertEqual(kwargs['env']['GIT_OPTIONAL_LOCKS'], '0')
                tracked_path = b'tracked' if tracked.read_text() == 'one' else b'tracked changed'
                return (b'# branch.oid ' + b'a' * 40 + b'\0'
                        + b'1 .M N... 100644 100644 100644 ' + b'b' * 40 + b' ' + b'b' * 40 + b' ' + tracked_path + b'\0'
                        + b'u UU N... 100644 100644 100644 100644 ' + b'd' * 40 + b' ' + b'e' * 40 + b' ' + b'f' * 40 + b' conflict\0'
                        + b'2 R. N... 100644 100644 100644 ' + b'c' * 40 + b' ' + b'c' * 40 + b' R100 renamed\0old-name\0'
                        + b'? src/new_mod.py\0'
                        + b'? tasks/demo/verify.json\0')
            with patch.object(cli.subprocess, 'check_output', side_effect=fake_git):
                first = cli.workspace_fingerprint(root)
                self.assertEqual(first['git_head'], 'a' * 40)
                self.assertEqual(first['dirty_files'], 5)
                untracked_src.write_text('v2')
                self.assertNotEqual(cli.workspace_fingerprint(root)['dirty_sha256'], first['dirty_sha256'])
                untracked_src.write_text('v1')
                evidence = root / 'verify.json'
                evidence.write_text(json.dumps({'ok': True, 'tests': {'ran': 1, 'returncode': 0}, 'workspace_fingerprint': first}))
                real = cli.workspace_fingerprint
                with patch.object(cli, 'workspace_fingerprint', side_effect=lambda: real(root)):
                    kwargs = dict(task_dir=root, task_kind='code', author='codex', reviewer='deepseek', author_log=root/'author', review_file=root/'review', verify_evidence=evidence, require_matching_fingerprint=True, delivery_files=[untracked_src])
                    with self.assertRaisesRegex(gate.GateInputError, 'trusted check'):
                        gate.check_delivery(**kwargs)
                    kwargs['task_kind'] = 'research'
                    self.assertTrue(gate.check_delivery(**kwargs)['ok'])
                    tracked.write_text('two')
                    with self.assertRaisesRegex(ValueError, 'verification evidence'):
                        gate.check_delivery(**kwargs)
                    evidence.write_text('{"ok": true}')
                    with self.assertRaisesRegex(ValueError, 'verification evidence'):
                        gate.check_delivery(**kwargs)


if __name__ == "__main__":
    unittest.main()
