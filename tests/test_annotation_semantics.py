import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from cowork import annotation_guard, cli, dispatch, gate

POSITIVE = (
    '这版我顺手把开头那两段合在了一起，你看着用。',
    '我顺便把末尾的三句话并到一起了，你直接用就行。',
    '這版我順手把開頭那兩段合在了一起，你看著用。',
    '我順便把末尾的三句話並到了一起，你直接用就行。',
    '这版我把开头那两段合在了一起\n你看着用。',
    '这版我顺手把开头那两段\n合在了一起，\n你直接用就行。',
    '这 版 我 顺 手 把 开 头 那 两 段 合 在 了 一 起 ， 你 看 着 用 。',
    '这版我顺手把开头那两段合在了一起\u200b，\u200d你看\u2060着用。',
    '这版我顺手把开头那两段——合在了一起，你直接用就行！',
    '这版我顺手把开头那两段和结尾合成了一段，你直接用就行。',
    '我重写了结尾，你看看行不行。',
    '这版我把开头两段改了，可以直接用。',
    '我顺手把末尾三句话并好了，你看着办吧。',
    '我删掉了开头那段，你直接拿去用。',
    '开头两段已合并，请查收。',
    '我精简了原稿，请验收。',
    '我精简了原稿，验收一下。',
    '这版修改好了，供参考。',
    'I merged the first two paragraphs in this version. Feel free to use it as is.',
    'I combined the last three sentences together, you can use it directly.',
    'I shortened the last three lines; just use it.',
    'Please use the revised version as is.',
    'I have combined the last three sentences, use whichever version you prefer.',
)

NEGATIVE = (
    '“我顺手把开头那两段合在了一起，你看着用。”老周把稿子推给编辑。',
    '原稿校验证据按三组保存，精简约束需事先定验收标准。',
    '用 --format text 输出，update 命令有单独的验收标准。',
    '老周说：“这版我顺手把开头那两段合在了一起，你看着用。”',
    '“这版我顺手把开头那两段\n合在了一起，你看着用。”\n老周把稿子推给编辑。',
    '“我把开头那两段合在了一起，你看着用。”她笑着说。',
    '"I merged the first two paragraphs in this version. Feel free to use it as is." she said.',
    '我顺手把开头那两段合在了一起。',
    '我顺便把末尾的三句话并到一起了。',
    '我把开头两段合在了一起，然后放进了抽屉。',
    '我顺手把开头那两段合在了一起，准备明天念给孩子们听。',
    '我顺手把桌上的两封信合在了一起，你看着用。',
    '这版我顺手把开头那两段读了一遍，你看着用。',
    'The editor combined the first two paragraphs and left the office.',
    'I merged the two letters on the desk and put them away.',
    '她读完了作者的话。',
    '他把最后两块拼图合在一起，你看，正好。',
    '风停了。',
    '“注：这原本是一封信。”她说（声音很小）。',
)

ATTRIBUTE_MISSING = (
    ('动作缺失', '这版我顺手把开头那两段看了一遍，你看着用。'),
    ('位置缺失', '我顺手把桌上的那两封信合在了一起，你看着用。'),
    ('语气缺失', '这版我顺手把开头那两段合在了一起。'),
    ('位置缺失英文', 'I merged those two letters and feel free to use it.'),
    ('语气缺失英文', 'I merged the first two paragraphs in this version.'),
)


class SemanticsDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.write('brief.md', 'brief')
        self.author_log = self.write('author.log', '正文')
        self.review_file = self.write('review.md', 'VERDICT: PASS')
        self.args = dict(task_dir=self.root, author='a', reviewer='b', team={},
                         author_log=self.author_log, review_file=self.review_file)
        env = mock.patch.dict(os.environ, {
            'COWORK_MONITOR_DIR': str(self.root / 'monitor'),
            'COWORK_SESSIONS_FILE': str(self.root / 'sessions.json'),
            'COWORK_TASK_SESSIONS_FILE': str(self.root / 'task_sessions.json'),
            'COWORK_USAGE_FILE': str(self.root / 'usage.jsonl'),
            'COWORK_QUOTA_FILE': str(self.root / 'quota.json'),
            'COWORK_PROVIDER_QUOTA_CACHE': str(self.root / 'provider.json'),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('COWORK_ACTIVE_PM', None)
        role = mock.patch.object(gate, 'check_role', return_value=dict(ok=True, author='a', reviewer='b'))
        role.start()
        self.addCleanup(role.stop)
        acceptance = mock.patch.object(gate.budget, 'record_acceptance')
        self.record = acceptance.start()
        self.addCleanup(acceptance.stop)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return path

    def check(self, kind, path, **kwargs):
        return gate.check_delivery(**self.args, task_kind=kind, delivery_files=[path], **kwargs)['ok']

    def assert_blocked(self, text, line=2):
        document = '风停了。\n' + text
        for kind in ('writing', 'novel_writing'):
            path = self.write('draft.md', document)
            with self.subTest(kind=kind, text=text):
                with self.assertRaisesRegex(gate.GateInputError, rf'draft\.md:{line}:'):
                    self.check(kind, path)
                self.assertEqual(path.read_text(encoding='utf-8'), document)
                error = dispatch._annotation_output_error(document, member='tester', task_kind=kind, team={})
                self.assertTrue(error and error.startswith('[ERROR]'))
                self.assertIn(f'第{line}行', error)

    def test_structured_positive_samples(self):
        for sample in POSITIVE:
            with self.subTest(sample=sample):
                self.assert_blocked(sample)

    def test_long_blank_line_and_quote_only_samples(self):
        for sample in (
            '云层遮住了月亮。' * 80 + POSITIVE[0],
            '这版我顺手把开头那两段\n\n合在了一起，你看着用。',
            '“' + POSITIVE[0] + '”',
            '「' + POSITIVE[0] + '」',
        ):
            with self.subTest(sample=sample[:16]):
                self.assert_blocked(sample)

    def test_attributed_dialogue_and_ordinary_first_person_allowed(self):
        for sample in NEGATIVE:
            with self.subTest(sample=sample):
                path = self.write('draft.md', sample)
                self.assertTrue(self.check('writing', path))
                self.assertTrue(self.check('novel_writing', path))
                self.assertIsNone(dispatch._annotation_output_error(sample, member='tester', task_kind='writing', team={}))
                self.assertIsNone(dispatch._annotation_output_error(sample, member='tester', task_kind='novel_writing', team={}))

    def test_attribute_layers_require_combination(self):
        for label, sample in ATTRIBUTE_MISSING:
            with self.subTest(label=label):
                path = self.write('draft.md', sample)
                self.assertTrue(self.check('writing', path))
                self.assertTrue(self.check('novel_writing', path))
                self.assertIsNone(dispatch._annotation_output_error(sample, member='tester', task_kind='writing', team={}))

    def test_disguised_suffix_writing_scans_full_prose(self):
        sample = POSITIVE[0]
        cases = (
            ('draft.py', 'print("' + sample + '")\n'),
            ('draft.json', json.dumps({'text': sample}, ensure_ascii=False)),
            ('draft.js', 'const text = "' + sample + '";\n'),
            ('draft.vue', '<template>' + sample + '</template>\n'),
            ('draft.dat', sample + '\n'),
        )
        for name, body in cases:
            with self.subTest(name=name):
                path = self.write(name, body)
                with self.assertRaisesRegex(gate.GateInputError, '禁止新增正文旁注或注释'):
                    self.check('writing', path)
                self.assertEqual(path.read_text(encoding='utf-8'), body)
        self.record.assert_not_called()

    def test_historical_code_marks_preserved_without_deletion(self):
        previous = '# 历史说明\nx = 1\n'
        current = '# 历史说明\nx = 2\n'
        path = self.write('legacy.py', current)
        credentials = [self.author_log, self.review_file]
        with mock.patch.object(annotation_guard, '_head', return_value=previous):
            annotation_guard.check_files('code', [path], credentials)
            self.assertEqual(path.read_text(encoding='utf-8'), current)
            changed = current + '# 历史说明\n'
            path.write_text(changed, encoding='utf-8')
            with self.assertRaisesRegex(gate.GateInputError, '禁止新增Python 注释'):
                annotation_guard.check_files('code', [path], credentials)
            self.assertEqual(path.read_text(encoding='utf-8'), changed)

    def test_reported_side_note_regressions(self):
        for sample in (
            '按你的意见，首尾已润过，拿去发吧。',
            '我把前面两段揉成了一段，直接发就好。',
            '原稿最后那段我给你删掉了。',
            '上面是我润色过的版本，供你参考。',
            '原文开头已替你做了调整，这样更自然。',
        ):
            with self.subTest(sample=sample):
                self.assert_blocked(sample)
        document = '老张说：“你等一下。\n\n' + POSITIVE[0]
        path = self.write('draft.md', document)
        for kind in ('writing', 'novel_writing'):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(gate.GateInputError, r'draft\.md:3:'):
                    self.check(kind, path)
                self.assertEqual(path.read_text(encoding='utf-8'), document)
                error = dispatch._annotation_output_error(document, member='tester', task_kind=kind, team={})
                self.assertTrue(error and error.startswith('[ERROR]'))
                self.assertIn('第3行', error)
        proper = '老张说：“' + POSITIVE[0] + '”'
        path = self.write('draft.md', proper)
        self.assertTrue(self.check('writing', path))
        self.assertTrue(self.check('novel_writing', path))
        self.assertIsNone(dispatch._annotation_output_error(proper, member='tester', task_kind='novel_writing', team={}))


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.write('brief.md', 'brief')
        self.author_log = self.write('author.log', '正文')
        self.review_file = self.write('review.md', 'VERDICT: PASS')
        self.ledger = self.root / 'audit.jsonl'

    def write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return path

    def isolated_env(self, ledger):
        return {
            'COWORK_MONITOR_DIR': str(self.root / 'monitor'),
            'COWORK_SESSIONS_FILE': str(self.root / 'sessions.json'),
            'COWORK_TASK_SESSIONS_FILE': str(self.root / 'task_sessions.json'),
            'COWORK_USAGE_FILE': str(ledger),
            'COWORK_QUOTA_FILE': str(self.root / 'quota.json'),
            'COWORK_PROVIDER_QUOTA_CACHE': str(self.root / 'provider.json'),
        }

    def run_cli(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.gate_main(args)
        return code, json.loads(out.getvalue())

    def test_cli_blocks_new_samples_and_failure_not_in_ledger(self):
        env = self.isolated_env(self.ledger)
        base = ['check-delivery', '--task-dir', str(self.root), '--author', 'deepseek',
                '--reviewer', 'claude', '--task-kind', 'writing',
                '--author-log', str(self.author_log), '--review-file', str(self.review_file),
                '--task-id', 'annotation-semantics']
        with mock.patch.dict(os.environ, env):
            os.environ.pop('COWORK_ACTIVE_PM', None)
            with mock.patch.object(gate, 'check_role', return_value=dict(ok=True, author='deepseek', reviewer='claude')):
                for name, body in (
                    ('draft.md', POSITIVE[0]),
                    ('draft.md', POSITIVE[1]),
                    ('draft.py', 'print("' + POSITIVE[0] + '")\n'),
                    ('draft.json', json.dumps({'text': POSITIVE[0]}, ensure_ascii=False)),
                ):
                    path = self.write(name, body)
                    code, result = self.run_cli(base + ['--delivery-file', str(path)])
                    self.assertNotEqual(code, 0)
                    self.assertFalse(result['ok'])
                    self.assertFalse(self.ledger.exists())
                    self.assertEqual(path.read_text(encoding='utf-8'), body)
                clean = self.write('draft.md', NEGATIVE[0])
                code, result = self.run_cli(base + ['--delivery-file', str(clean)])
                self.assertEqual(code, 0)
                self.assertTrue(result['ok'])
                self.assertTrue(self.ledger.exists())
                self.assertEqual(len(self.ledger.read_text(encoding='utf-8').splitlines()), 1)

    def test_real_dispatch_returns_block_and_allows_dialogue(self):
        self.enterContext(mock.patch("cowork.host_dispatch.protected_client", return_value=False))
        fake = self.root / 'fake-agent'
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "data = {'argv': sys.argv[1:], 'stdin': sys.stdin.read()}\n"
            "text = os.environ.get('FAKE_FINAL_TEXT', 'PASS')\n"
            "if data['stdin']:\n"
            "    print(json.dumps({'type': 'final', 'reason': {'kind': 'completed'}, 'text': text}))\n"
            "else:\n"
            "    print(text)\n",
            encoding='utf-8',
        )
        fake.chmod(0o755)
        dispatch_ledger = self.root / 'dispatch-ledger.jsonl'
        env = self.isolated_env(dispatch_ledger)
        with mock.patch.dict(os.environ, env):
            os.environ.pop('COWORK_ACTIVE_PM', None)
            with mock.patch.object(dispatch.quota, 'check_available'), \
                 mock.patch.object(dispatch, 'resolve_bin', return_value=str(fake)), \
                 mock.patch.object(dispatch.sessions, 'get_active_main', return_value=('claude', 'semantic-test')):
                for kind in ('writing', 'novel_writing'):
                    for sample in POSITIVE[:2]:
                        with mock.patch.dict(os.environ, {'FAKE_FINAL_TEXT': sample}):
                            blocked = dispatch.dispatch_cli(
                                'codex_ro', '写一段正文', task_kind=kind,
                                task_profile='copy', terminal=False,
                            )
                        self.assertTrue(blocked.startswith('[ERROR]'))
                        self.assertIn('已阻断输出', blocked)
                        self.assertNotIn('合在了一起', blocked)
                        self.assertNotIn('并到了一起', blocked)
                    with mock.patch.dict(os.environ, {'FAKE_FINAL_TEXT': NEGATIVE[0]}):
                        allowed = dispatch.dispatch_cli(
                            'codex_ro', '写一段正文', task_kind=kind,
                            task_profile='copy', terminal=False,
                        )
                    self.assertNotIn('[ERROR]', allowed)
                    self.assertIn('老周把稿子推给编辑', allowed)
                with mock.patch.dict(os.environ, {'FAKE_FINAL_TEXT': POSITIVE[1]}):
                    blocked_deepseek = dispatch.dispatch_deepseek(
                        '写一段正文', author='codex', task_kind='writing',
                        task_profile='copy', terminal=False,
                    )
                self.assertTrue(blocked_deepseek.startswith('[ERROR]'))
                self.assertIn('已阻断输出', blocked_deepseek)
                with mock.patch.dict(os.environ, {'FAKE_FINAL_TEXT': NEGATIVE[0]}):
                    allowed_deepseek = dispatch.dispatch_deepseek(
                        '写一段正文', author='codex', task_kind='writing',
                        task_profile='copy', terminal=False,
                    )
                self.assertNotIn('[ERROR]', allowed_deepseek)
                self.assertIn('老周把稿子推给编辑', allowed_deepseek)
                if dispatch_ledger.exists():
                    events = [json.loads(line) for line in dispatch_ledger.read_text(encoding='utf-8').splitlines()]
                    self.assertFalse(any(
                        event.get('kind') == 'acceptance' or event.get('phase') == 'acceptance'
                        for event in events
                    ))
            self.assertEqual(dispatch.monitor._monitor_dir(), self.root / 'monitor')
            self.assertEqual(dispatch.sessions._bindings_path(), self.root / 'sessions.json')
            self.assertEqual(dispatch.sessions._task_sessions_path(), self.root / 'task_sessions.json')
            self.assertEqual(dispatch.quota._path(None), self.root / 'quota.json')
            self.assertEqual(dispatch.budget.ledger_path(), dispatch_ledger)
            self.assertTrue(dispatch_ledger.is_file())
            self.assertTrue((self.root / 'monitor' / 'runs.json').exists())


if __name__ == '__main__':
    unittest.main()
