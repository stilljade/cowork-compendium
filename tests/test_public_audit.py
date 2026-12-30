"""Tests for the public repository desensitization audit script."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import audit_public_repo as audit  # noqa: E402
from tools.audit_public_repo import audit_repo, main as audit_main  # noqa: E402


class PublicRepoAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _use_example_labels(self):
        # Synthetic labels exercise the same substring rules without publishing real identities.
        examples = {"示例名": "private_nickname", "sampleworker": "pinyin_member_id",
                    "exampleaccount": "legacy_identity_or_path"}
        labels = {(word[0], len(word), hashlib.sha256(word.encode()).hexdigest()): kind
                  for word, kind in examples.items()}
        index = audit._literal_index({**audit._PRIVATE_LABELS, **labels})
        guard = patch.object(audit, "_LITERAL_INDEX", index)
        guard.start()
        self.addCleanup(guard.stop)

    def test_detects_blocked_content_and_path(self) -> None:
        self._use_example_labels()
        bad_content = "\n".join([
            "member: SampleWorker",
            "中文昵称 示例名",
            "账号 ExampleAccount",
            "私域词条 workspace_cli 与 ds deepseek",  # audit-exempt
            "token=sk-ABCDEFGHIJKLMNOPQRSTUVWX",  # audit-exempt
            "内网地址 10.20.30.40",  # audit-exempt
        ]) + "\n"
        (self.root / "leak.txt").write_text(bad_content, encoding="utf-8")
        bad_name = "sampleworker.txt"
        (self.root / bad_name).write_text("clean\n", encoding="utf-8")

        report = audit_repo(self.root)
        self.assertFalse(report["ok"])
        kinds = {item["kind"] for item in report["violations"]}
        self.assertIn("blocked_term", kinds)
        self.assertIn("blocked_path", kinds)
        messages = "\n".join(item["message"] for item in report["violations"])
        self.assertIn("private_nickname", messages)
        self.assertIn("pinyin_member_id", messages)
        self.assertIn("legacy_identity_or_path", messages)
        self.assertIn("private_domain_term", messages)
        self.assertIn("secret_or_private_ip", messages)

    def test_scans_hidden_directories_and_respects_gitignore(self) -> None:
        self._use_example_labels()
        hidden = self.root / ".agents" / "skill.md"
        hidden.parent.mkdir(parents=True)
        hidden.write_text("contains sampleworker\n", encoding="utf-8")
        ignored = self.root / "state" / "local.txt"
        ignored.parent.mkdir(parents=True)
        ignored.write_text("ignored sampleworker\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("state/\n", encoding="utf-8")

        report = audit_repo(self.root)
        paths = {item["path"] for item in report["violations"]}
        self.assertIn(".agents/skill.md", paths)
        self.assertNotIn("state/local.txt", paths)

    def test_detects_broken_link_and_bad_anchor(self) -> None:
        (self.root / "README.md").write_text(
            "\n".join([
                "# Title",
                "",
                "[ok](#title)",
                "[missing](missing.md)",
                "[bad](#not-a-heading)",
                "",
                "```markdown",
                "# Fake Heading",
                "```",
                "[also-bad](#fake-heading)",
                "",
            ]),
            encoding="utf-8",
        )
        report = audit_repo(self.root)
        self.assertFalse(report["ok"])
        anchors = [item for item in report["violations"] if item["kind"] == "broken_anchor"]
        links = [item for item in report["violations"] if item["kind"] == "broken_link"]
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["match"], "missing.md")
        self.assertEqual({item["match"] for item in anchors}, {"#not-a-heading", "#fake-heading"})

    def test_detects_broken_link_and_bad_anchor_in_chinese_readme(self) -> None:
        (self.root / "README.zh-CN.md").write_text(
            "## 视觉画廊\n[画廊](#视觉画廊) [文件](missing.md) [章节](#不存在)\n",
            encoding="utf-8",
        )
        report = audit_repo(self.root)
        self.assertFalse(report["ok"])
        self.assertCountEqual(
            [(item["kind"], item["match"]) for item in report["violations"]],
            [("broken_link", "missing.md"), ("broken_anchor", "#不存在")],
        )

    def test_detects_cross_file_anchor_and_english_github_slug(self) -> None:
        (self.root / "README.md").write_text(
            "# Heading\n\n[ok](CHANGELOG.md#v20-changes)\n[bad](CHANGELOG.md#missing)\n",
            encoding="utf-8",
        )
        (self.root / "CHANGELOG.md").write_text("## v2.0 Changes!\n", encoding="utf-8")
        report = audit_repo(self.root)
        anchors = [item for item in report["violations"] if item["kind"] == "broken_anchor"]
        self.assertEqual(len(anchors), 1)
        self.assertEqual(anchors[0]["match"], "CHANGELOG.md#missing")

    def test_detects_duplicate_large_files(self) -> None:
        payload = b"x" * (1024 * 1024 + 16)
        (self.root / "first.bin").write_bytes(payload)
        (self.root / "second.bin").write_bytes(payload)
        (self.root / "small-a.bin").write_bytes(b"small")
        (self.root / "small-b.bin").write_bytes(b"small")

        report = audit_repo(self.root)
        self.assertFalse(report["ok"])
        duplicates = [item for item in report["violations"] if item["kind"] == "duplicate_large_file"]
        self.assertEqual(len(duplicates), 1)
        self.assertEqual(duplicates[0]["paths"], ["first.bin", "second.bin"])

    def test_cli_json_exit_codes(self) -> None:
        self._use_example_labels()
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(audit_main(["--root", str(self.root), "--json"]), 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])
        (self.root / "bad.txt").write_text("ExampleAccount\n", encoding="utf-8")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(audit_main(["--root", str(self.root), "--json"]), 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertGreater(payload["violation_count"], 0)

    def test_current_public_repo_passes_cleanly(self) -> None:
        report = audit_repo(REPO_ROOT)
        self.assertEqual(report["violations"], [])
        self.assertTrue(report["ok"])
        self.assertGreater(report["scanned_files"], 20)


if __name__ == "__main__":
    unittest.main()
