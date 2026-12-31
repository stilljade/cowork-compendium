import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from cowork import annotation_guard, cli, gate


class DeliveryGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.write('brief.md', 'brief')
        self.args = dict(task_dir=self.root, author='a', reviewer='b', team={},
                         author_log=self.write('author.log', '正文'), review_file=self.write('review.md', 'VERDICT: PASS'))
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

    def check(self, kind, *paths, **kwargs):
        if kind in ('code', 'script') and 'verify_evidence' not in kwargs:
            annotation_guard.check_files(kind, paths, [self.args['author_log'], self.args['review_file']])
            return True
        return gate.check_delivery(**self.args, task_kind=kind, delivery_files=paths, **kwargs)['ok']

    def test_required_files_and_legacy(self):
        for kind in ('code', 'script', 'writing', 'novel_writing'):
            for brief in ('brief', f'# t\n\n{kind}\n\nPM c · 主写 a · 复核 b\n\n## 业务目标\n目标'):
                self.write('brief.md', brief)
                for binding in ({}, dict(task_id='t'), dict(attempt_id='a'), dict(task_id='t', attempt_id='a')):
                    with self.subTest(kind=kind, binding=binding), self.assertRaisesRegex(gate.GateInputError, '--delivery-file'):
                        gate.check_delivery(**self.args, task_kind=kind, **binding)
                for paths in ([], (), [''], ['  '], [None]):
                    with self.assertRaises(gate.GateInputError):
                        gate.check_delivery(**self.args, task_kind=kind, delivery_files=paths)
        self.record.assert_not_called()
        self.write('author.log', '第一行\n注：不应出现在正文')
        self.assertTrue(self.check('writing', self.write('book.txt', '日落。'), task_id='t'))
        self.assertTrue(self.check('research'))

    def test_independent_files(self):
        link = self.root / 'link'
        link.symlink_to(self.write('book', 'chapter'))
        alias = self.root / 'alias'
        alias.hardlink_to(self.args['author_log'])
        folder = self.root / 'folder'
        folder.symlink_to(self.root, target_is_directory=True)
        for path in (link, alias, folder / 'book', self.root, self.root / 'missing', self.write('empty', ''),
                     self.write('blank', ' \n'), self.write('hidden', '\u200b'), self.root / 'brief.md',
                     self.write('thread.md', 'thread'), self.args['review_file'], self.args['author_log']):
            with self.subTest(path=path), self.assertRaises(gate.GateInputError):
                self.check('writing', path, attempt_id='a')
        self.record.assert_not_called()

    def test_other_credentials(self):
        credential = self.write('proof.json', '{"ok":true}')
        alias = self.root / 'alias.md'
        alias.hardlink_to(credential)
        for key in ('verify_evidence', 'fallback_evidence', 'web_receipt', 'google_flow_evidence', 'chatgpt_web_evidence'):
            for path in (credential, alias):
                with self.subTest(key=key, path=path), self.assertRaisesRegex(gate.GateInputError, '凭据'):
                    self.check('writing', path, **{key: credential})
        self.record.assert_not_called()

    def test_prose_variants(self):
        for line in ('（编者注：待删）', '【AI注：检查地名】', '> **修改说明**：替换了开头。', '以上就是修改后的版本。',
                     '我把第二段改成了对话。', '我重写了结尾。', '1. > ２） **作者的话**', '>> 3. Agent 注：完成',
                     '好的，这是修改后的版本。', 'PS 这里要改', '1. **修改说明**：改过',
                     '风停了。（修改说明：删去一行）', '风停了。译注：地名', '风停了。Ｐ．Ｓ．：明天再查',
                     '风停了。\u200b编\u200d者注：待删', '（ＡＩ注：待删）', '（我已修改了第二段。）'):
            with self.subTest(line=line), self.assertRaisesRegex(gate.GateInputError, 'draft.md:2:'):
                self.check('novel_writing', self.write('draft.md', '雨声。\n' + line))
        self.record.assert_not_called()

    def test_prose_and_diagnostics(self):
        for line in ('旁注：', '注释：', '注解:', '脚注1：', '【译注】', '正文（作者注：例）', '## **编者按**',
                     '**修改说明：**', '正文[^1]', '<!-- hidden -->', '以下是修改后的正文：', '如需调整，我可以继续。',
                     '### **Editor’s note:**', 'word (Note: aside)', 'Footnote:', 'Here is your revised draft:',
                     'Let me know if you need changes.'):
            text = '第一行\n' + line + '私密内容'
            path = self.write('draft.md', text)
            with self.subTest(line=line), self.assertRaisesRegex(gate.GateInputError, 'draft.md:2:') as error:
                self.check('research', path)
            self.assertNotIn('私密内容', str(error.exception))
            self.assertEqual(path.read_text(encoding='utf-8'), text)
        self.record.assert_not_called()

    def test_normal_prose(self):
        text = ('# 第一章 注意潮水\n“注：这原本是一封信。”她说（声音很小）。\n注意：不要按下按钮。\n'
                '## 如何解析注释\n| 注解 | 用途 |\nhttps://example.org/books#note\n'
                'He said, “Note: stay.”\nThe author notes the difference (see page 4).\nHe took notes\n'
                '“我把第二段改成了对话。”她说。\n她读完了作者的话。\n正文（去年还有人来游泳）。')
        self.assertTrue(self.check('novel_writing', self.write('novel.md', text)))

    def test_python(self):
        for source in ('x = 1  # extra', '"doc"', 'class C:\n    "doc"', 'def f():\n    "doc"',
                       'x = ', '# WHY: details', 'x = 1 # noqa', '#!/usr/bin/env python3 extra',
                       '# coding: bogus', '# coding: utf-8 extra', 'x = 1\n# coding: utf-8'):
            for kind in ('writing', 'code', 'research'):
                with self.subTest(source=source, kind=kind), self.assertRaises(gate.GateInputError):
                    self.check(kind, self.write('app.py', source))
        self.record.assert_not_called()
        for source in ('x: int = 1', 'def f(x: str): pass', 'async def f() -> str: pass', '@wrap\ndef f(): pass',
                       '#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\ns = "# not a comment @a"\nx = a @ b',
                       '# coding=utf-8\nx = 1'):
            self.assertTrue(self.check('code', self.write('app.py', source)))

    def test_only_new_marks(self):
        previous = 'def f(x: int):\n    "doc"\n    return x  # old\n'
        current = '\n' + previous.replace('return x', 'return x + 1')
        with mock.patch.object(annotation_guard, '_head', return_value=previous):
            self.assertTrue(self.check('code', self.write('app.py', current)))
            self.assertTrue(self.check('code', self.write('app.py', current.replace('int', 'str'))))
            for change in (current + '# old\n', current.replace('doc', 'new')):
                with self.assertRaises(gate.GateInputError):
                    self.check('code', self.write('app.py', change))

    def test_gitignore_patterns_and_comment_delta(self):
        previous = '# existing\nstate/\n'
        current = previous + 'state/.quota_cooldowns.json.*\n\\#literal\n'
        with mock.patch.object(annotation_guard, '_head', return_value=previous):
            self.assertTrue(self.check('code', self.write('.gitignore', current)))
            with self.assertRaisesRegex(gate.GateInputError, '代码注释'):
                self.check('code', self.write('.gitignore', current + '# extra\n'))
            with self.assertRaisesRegex(gate.GateInputError, '不支持'):
                self.check('code', self.write('.unknown', current))

    def test_js_literals_and_division(self):
        for suffix in ('.js', '.mjs', '.cjs', '.ts', '.mts', '.cts', '.jsx', '.tsx'):
            for code in (
                r'const a = /\/\*.*?\*\//gs;',
                r'const b = /\/\//;',
                r'let r = /[/]*/;',
                r'const flags = /a\//gi;',
                r'const r = /[/*]\/[a-z\]]/u;',
                r'x => !/(?:^|\/)(?:generated|docs?)\//i.test(x)',
                r'ref.replace(/^refs\/(heads|remotes)\//, "")',
                r'if (ok) /a\//g.test(a);',
                r'function f() {return /a\//g}',
                r'let a = total / count / 4;',
                r'let x = a / /a\//.test(b);',
                r'let x = ok ? /a\// : /b\//;',
                r'let s = `raw // ${/a\//g.test(s) ? `/*${{key: /[/]*/}.key}` : n / 2}`;',
                r'let s = `raw \`${/a\//.source}`;',
                r'let s = "x // /* "; const n = a++ / 3;',
            ):
                with self.subTest(suffix=suffix, code=code):
                    self.assertEqual(list(annotation_guard._marks(code, suffix)), [])
                    for mark in ('// real', '/* real */'):
                        self.assertEqual(list(annotation_guard._marks(code + mark, suffix)), [(1, '代码注释', mark)])

    def test_js_statement_and_expression_boundaries(self):
        for source in (
            "for (const x of /'/.exec(s)) {}", 'for (const x of /[//]/) {}',
            'class A {}\n/[//]/.test(x)', "class A {}\n/'/.test(x)",
            'const x = function() {} / b', 'const x = class {} / b',
            'let of=1;of / b', 'for (let of = 2; of / 2; of--) {}',
            'const y = function f(){} / d', 'function f(){}\n/[//]/.test(x)',
            'class A extends mixin(B) {}\n/[//]/.test(x)',
            'const f = async function (){} / 2', "async function f(){}\n/'/.test(x)",
        ):
            with self.subTest(source=source):
                self.assertEqual(list(annotation_guard._marks(source, '.js')), [])
                for mark in ('// real', '/* real */'):
                    added = list(annotation_guard._marks(source + ' ' + mark, '.js'))
                    self.assertEqual(added, [(1 + source.count('\n'), '代码注释', mark)])

    def test_js_real_comments_survive(self):
        for code, num, mark in (
            (r'const s = /a\//g// real', 1, '// real'),
            (r'const s = /a\///* real */', 1, '/* real */'),
            (r'const s = /a\//// real', 1, '// real'),
            (r'let n = a / b /* real */ / d;', 1, '/* real */'),
            (r'const n = list[0] / b // real', 1, '// real'),
            (r'const n = foo.return / b /* real */', 1, '/* real */'),
            (r'const n = f(x) / b /* real */', 1, '/* real */'),
            (r'const n = data! / b /* real */', 1, '/* real */'),
            (r'const n = data! / b // real', 1, '// real'),
            ('const n = 42;\u2028// real', 2, '// real'),
            ('const n = 42;\r\n// real', 2, '// real'),
            (r'const n = (i++) / b /* real */', 1, '/* real */'),
            (r'const s = `// ${a / b /* real */ + 1}`;', 1, '/* real */'),
            ('const s = `x\n${`b${x // real\n}`}`;', 2, '// real'),
            (r'const a = /[//]/; /* real */', 1, '/* real */'),
            ('const n=1;\n/* first\nlast */', 2, '/* first\nlast */'),
        ):
            with self.subTest(code=code):
                self.assertEqual(list(annotation_guard._marks(code, '.ts')), [(num, '代码注释', mark)])
        previous = r'const p=/a\//g; // kept'
        changed = r'const p=/a\//i; // kept'
        with mock.patch.object(annotation_guard, '_head', return_value=previous):
            self.assertTrue(self.check('code', self.write('filter.ts', changed)))
            for addition in ('\n// kept', '\n/* new */', '\nconst t = `${a /* true */}`;'):
                with self.assertRaisesRegex(gate.GateInputError, 'filter.ts:2'):
                    self.check('code', self.write('filter.ts', changed + addition))

    def test_other_languages(self):
        for name, source in (('a.ts', 'x(); // hint'), ('a.js', '/* block\nmore */'), ('a.sql', 'select 1; -- hint'),
                             ('a.css', 'a {} /* hint */'), ('a.html', '<!-- hint -->'), ('a.yml', 'a: b # hint'),
                             ('a.sh', '#!/bin/sh\n# note'), ('run', '#!/usr/bin/env python3\nx = 1 # hint'),
                             ('a.go', '//go:build linux too much'), ('a.swift', '// swift-tools-version: 6.0 note'),
                             ('a.sh', '#!/bin/sh extra'), ('a.yml', '#!/bin/sh'), ('a.unknown', 'x'),
                             ('a.js', '#!/usr/bin/env node extra'), ('a.js', 'const x = 1; // WHY: extra')):
            with self.subTest(name=name), self.assertRaises(gate.GateInputError):
                self.check('script', self.write(name, source))
        self.record.assert_not_called()
        for name, source in (('a.kt', '@Test fun f() {}'), ('a.java', 'void f(@Nullable String s) {}'),
                             ('a.swift', '@MainActor class C {}'), ('run', '#!/usr/bin/env python3\nx: int = 2'),
                             ('a.rs', '#![no_std]\nfn main() {}'),
                             ('a.go', '//go:build linux && !cgo\n\npackage main'), ('a.sh', '#!/bin/sh\necho ok'),
                             ('Package.swift', '// swift-tools-version: 6.0\nimport PackageDescription'),
                             ('a.sql', "select '-- hint';"), ('a.css', 'a {background:url(https://example.com/a)}'),
                             ('a.yaml', 'url: https://example.com/#ref'), ('a.js', '#!/usr/bin/env node\nconst x = "https://example.org//"; const y = `/* hi */ @x`;')):
            with self.subTest(name=name):
                self.assertTrue(self.check('code', self.write(name, source)))

    def test_document_baseline(self):
        previous = '<!-- TEAM_ROUTING\nstart -->\n'
        with mock.patch.object(annotation_guard, '_head', return_value=previous):
            for name in ('SKILL.md', 'index.html'):
                path = self.write(name, previous + '新内容')
                self.assertTrue(self.check('code', path))
                with self.assertRaises(gate.GateInputError):
                    self.check('writing', path)
                for change in (previous * 2, previous.replace('start', 'other')):
                    with self.assertRaises(gate.GateInputError):
                        self.check('code', self.write(name, change))

    def test_git_warning_preserves_baseline_errors(self):
        warning = b"git: warning: confstr() failed with code 5: couldn't get path of DARWIN_USER_TEMP_DIR; using /tmp instead\n"
        path = self.write('sample.py', 'value = 1\n')
        with mock.patch.object(annotation_guard.subprocess, 'run') as run:
            run.return_value.returncode = 128
            run.return_value.stderr = warning + b"fatal: not a git repository"
            self.assertEqual(annotation_guard._head(path), '')
            run.return_value.stderr = warning + b"fatal: cannot read object"
            with self.assertRaises(gate.GateInputError):
                annotation_guard._head(path)

    def test_baseline_errors_block(self):
        with mock.patch.object(annotation_guard.subprocess, 'run', side_effect=annotation_guard.subprocess.TimeoutExpired('git', 5)):
            with self.assertRaises(gate.GateInputError):
                self.check('code', self.write('result.py', 'x = 1'))
        self.record.assert_not_called()

    def test_cli_multiple(self):
        args = ['check-delivery', '--task-kind', 'writing', '--task-id', 't']
        for key, value in self.args.items():
            if key != 'team':
                args.extend(['--' + key.replace('_', '-'), str(value)])
        for name, text in (('a.md', '正文'), ('b.md', '旁注：禁止')):
            args.extend(['--delivery-file', str(self.write(name, text))])
        with mock.patch.object(gate, 'load_team', return_value={}), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertNotEqual(cli.gate_main(args), 0)
            self.record.assert_not_called()
            self.write('b.md', '冬天到了。')
            self.assertEqual(cli.gate_main(args), 0)
            self.record.assert_called_once()
