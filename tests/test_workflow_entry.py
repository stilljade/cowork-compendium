import json
import io
import contextlib
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from tools import workflow_entry as entry


class EntryTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(tmp).resolve()
        self.root = self.home / 'hub with space'
        self.clients = list(entry.CLIENTS)
        for rel in self.clients:
            target = self.home / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('个人偏好\n' + entry.BEGIN + '\n旧规则\n' + entry.END + '\n保留约束\n')
            target.chmod(0o600)
        self.real = self.home / '.deepseek/AGENTS.md'
        self.skill = self.root / entry.SKILL
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text('# 流程\n## 0. 入口\nsessions claim pm decide gate check-delivery\n## 1. 规则')
        self.reference = self.skill.parent / 'references' / 'source.md'
        self.reference.parent.mkdir()
        self.reference.write_text('判据')
        (self.root / 'AGENTS.md').write_text('团队策略')
        self.config = self.root / 'config/team.json'
        self.config.parent.mkdir()
        (self.root / 'config/guide.json').write_text('{"schema_version": 1}')
        self.team = json.loads((entry.ROOT / 'config/team.json').read_text())
        self.config.write_text(json.dumps(self.team))

    def run_sync(self, check=False):
        return entry.synchronize(self.root, self.home, self.clients, check=check)

    def test_every_entry_tracks_source_and_roles(self):
        before = self.run_sync(check=True)
        self.assertFalse(before['ok'])
        self.assertEqual(before['drift'], self.clients)
        self.assertEqual(self.run_sync()['changed'], self.clients)
        self.assertFalse(self.real.is_symlink())
        self.assertEqual(entry.CLIENTS[".deepseek/AGENTS.md"], ("deepseek",))
        self.assertEqual(self.run_sync()['changed'], [])
        versions = {before['version']}
        for file in (self.skill, self.root / 'AGENTS.md', self.reference, self.config, self.root / 'config/guide.json'):
            file.write_text(file.read_text() + '\n')
            self.assertFalse(self.run_sync(check=True)['ok'])
            actual = self.run_sync()
            self.assertEqual(actual['changed'], self.clients)
            self.assertNotIn(actual['version'], versions)
            versions.add(actual['version'])
        snap = entry.snapshot(self.root)
        for member in ('doubao', 'codebuddy'):
            item = entry.entry_info(snap, member)
            self.assertEqual(item['pm'], member)
            self.assertFalse(item['paused'])
            self.assertIn(member, self.team['review_candidates'])
            for kind in ('code', 'script'):
                self.assertIn(member + '_rw', self.team['channel_routing'][kind])
        for k, v in self.team['pm_by_main_cli'].items():
            item = entry.entry_info(snap, k)
            self.assertEqual(item['pm'], v)
            self.assertEqual(item['direct'], k in self.team['policies']['pm_direct_author_by_main_cli'])
        for rel in self.clients:
            path = self.home / rel
            text = path.read_text()
            self.assertEqual(text.count(entry.BEGIN), 1)
            self.assertIn('CW-' + snap['version'][:16], text)
            self.assertTrue(text.startswith('个人偏好\n') and text.endswith('\n保留约束\n'))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_refuses_damaged_sources_redirects_and_unmanaged_files(self):
        old = self.real.read_bytes()
        other = self.home / self.clients[-1]
        orig = other.read_text()
        for bad in ('', '用户内容', entry.END + entry.BEGIN, orig + entry.END):
            other.write_text(bad)
            with self.assertRaises(ValueError):
                self.run_sync()
            self.assertEqual(old, self.real.read_bytes())
        other.write_text(orig)
        self.real.unlink()
        self.real.symlink_to(other)
        with self.assertRaises(ValueError):
            self.run_sync()
        self.real.unlink()
        self.real.write_bytes(old)
        self.skill.write_text('broken')
        with self.assertRaises(ValueError):
            self.run_sync()
        self.assertEqual(self.real.read_bytes(), old)

    def test_rolls_back_partial_updates_and_preserves_concurrent_edit(self):
        original = self.real.read_bytes()
        actual_change = entry.change
        other = self.home / self.clients[1]

        def race(path, old, new):
            if path == other:
                path.write_text('新偏好')
            actual_change(path, old, new)

        with mock.patch.object(entry, 'change', side_effect=race), self.assertRaises(ValueError):
            self.run_sync()
        self.assertEqual(self.real.read_bytes(), original)
        self.assertEqual(other.read_text(), '新偏好')

    def test_check_never_opens_a_writer(self):
        self.run_sync()
        folder = self.home / '.local/share/cowork-workflow'
        folder.mkdir(parents=True)
        (folder / 'install.json').write_text(json.dumps(dict(root=str(self.root), clients=self.clients)))
        args = ['workflow_entry.py', 'check', '--root', str(self.root)]
        with mock.patch.object(entry.sys, 'argv', args), mock.patch.object(Path, 'home', return_value=self.home), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(entry.main(), 0)
            self.assertTrue(json.loads(output.getvalue())['ok'])
            self.assertFalse((folder / 'sync.lock').exists())
            self.real.write_text(self.real.read_text().replace('团队策略', '待刷新'))
            self.assertEqual(entry.main(), 1)
            self.assertFalse((folder / 'sync.lock').exists())

    def test_unknown_entry_and_policy_mismatch_fail_closed(self):
        with self.assertRaises(ValueError):
            entry.entry_info(entry.snapshot(self.root), 'unknown')
        self.team['policies']['pm_direct_author_by_main_cli']['deepseek'] = 'codex'
        self.config.write_text(json.dumps(self.team))
        with self.assertRaises(ValueError):
            self.run_sync()

    def test_managed_block_injects_agents_once_and_links_to_skill(self):
        snap = entry.snapshot(self.root)
        block = entry.render(snap, ("codex", "chatgpt"))
        self.assertEqual(block.splitlines()[:2], [
            entry.BEGIN,
            f"规则版本 CW-{snap['version'][:16]} · 入口映射 codex → codex、chatgpt → codex",
        ])
        self.assertIn(f"'{self.root}/tools/workflow_entry.py' show --entry <实际入口>", block)
        self.assertEqual(block.count("团队策略"), 1)
        self.assertIn(f"操作细节见 `{entry.SKILL}`", block)
        self.assertNotIn("sessions claim", block)
        self.assertIn("sessions claim pm decide gate check-delivery", snap["body"])
        self.assertTrue(block.endswith(entry.END))
