from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cowork import cli, config, frozen_guard

_EXTERNAL_USER_PATH_ALLOWLIST = frozenset({
    "test_compendium_render.py",
    "test_frozen_guard.py",
})

_SAMPLE_FROZEN_TEAM = {
    "policies": {
        "frozen_paths": [
            "src/cowork/pill/",
            "tests/test_pill.py",
            "state/cache/swift-module-cache/",
            "tools/sample_frozen.py",
        ],
    },
}


class FrozenGuardTests(unittest.TestCase):
    def test_matches_frozen_directory_boundary_and_exact_file(self) -> None:
        self.assertTrue(frozen_guard.matches_frozen("src/cowork/pill/CoWorkPill.swift", "src/cowork/pill/"))
        self.assertTrue(frozen_guard.matches_frozen("./src/cowork/pill", "src/cowork/pill/"))
        self.assertFalse(frozen_guard.matches_frozen("src/cowork/pill_extra/x.py", "src/cowork/pill/"))
        self.assertTrue(frozen_guard.matches_frozen("tests/test_pill.py", "tests/test_pill.py"))
        self.assertFalse(frozen_guard.matches_frozen("tests/test_pill_extra.py", "tests/test_pill.py"))

    def test_check_frozen_paths_blocks_and_respects_allow(self) -> None:
        team = _SAMPLE_FROZEN_TEAM
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COWORK_ALLOW_FROZEN", None)
            blocked = frozen_guard.check_frozen_paths(
                ROOT,
                changed_paths=["src/cowork/pill/CoWorkPill.swift", "src/cowork/pill_extra/x.py"],
                team=team,
            )
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["violations"], ["src/cowork/pill/CoWorkPill.swift"])

            allowed = frozen_guard.check_frozen_paths(
                ROOT,
                changed_paths=["src/cowork/pill/CoWorkPill.swift"],
                allow=["src/cowork/pill/"],
                team=team,
            )
            self.assertTrue(allowed["ok"])
            self.assertEqual(allowed["violations"], [])

        with patch.dict(os.environ, {"COWORK_ALLOW_FROZEN": "tests/test_pill.py"}):
            env_ok = frozen_guard.check_frozen_paths(
                ROOT,
                changed_paths=["tests/test_pill.py"],
                team=team,
            )
            self.assertTrue(env_ok["ok"])

        with patch.dict(os.environ, {"COWORK_ALLOW_FROZEN": "*"}):
            star_ok = frozen_guard.check_frozen_paths(
                ROOT,
                changed_paths=["tools/sample_frozen.py"],
                team=team,
            )
            self.assertTrue(star_ok["ok"])

    def test_gate_check_frozen_cli_and_guide_payload(self) -> None:
        payload = cli.guide_payload()
        self.assertEqual(payload["frozen_paths"], frozen_guard.frozen_paths())
        with patch.object(
            frozen_guard,
            "check_frozen_paths",
            return_value={
                "ok": False,
                "frozen_paths": ["src/cowork/pill/"],
                "allowed": [],
                "violations": ["src/cowork/pill/CoWorkPill.swift"],
            },
        ):
            self.assertEqual(cli.gate_main(["check-frozen", "--json"]), 1)
        with patch.object(
            frozen_guard,
            "check_frozen_paths",
            return_value={
                "ok": True,
                "frozen_paths": ["src/cowork/pill/"],
                "allowed": ["src/cowork/pill/"],
                "violations": [],
            },
        ):
            self.assertEqual(cli.gate_main(["check-frozen", "--allow", "src/cowork/pill/", "--json"]), 0)

    def test_tests_do_not_introduce_new_hardcoded_user_paths(self) -> None:
        offenders: list[str] = []
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            if path.name in _EXTERNAL_USER_PATH_ALLOWLIST:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and "/Users/" in node.value:
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenders, [], f"禁止新增硬编码本机 /Users/ 路径: {offenders}")

    def test_ignored_frozen_baseline_and_untracked_nested_files(self) -> None:
        team = _SAMPLE_FROZEN_TEAM
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / ".gitignore").write_text("state/cache/\n", encoding="utf-8")
            cache_dir = repo / "state" / "cache" / "swift-module-cache"
            cache_dir.mkdir(parents=True)
            pcm_a = cache_dir / "a.pcm"
            pcm_a.write_text("v1", encoding="utf-8")
            baseline = repo / "state" / "frozen_baseline.json"
            rec = frozen_guard.record_ignored_baseline(repo, team=team, baseline_path=baseline)
            self.assertTrue(rec["ok"])
            self.assertIn("state/cache/swift-module-cache/", rec["digests"])

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("COWORK_ALLOW_FROZEN", None)
                ok_res = frozen_guard.check_frozen_paths(repo, team=team, baseline_path=baseline)
                self.assertTrue(ok_res["ok"])
                self.assertEqual(ok_res["violations"], [])

                pcm_a.write_text("v2", encoding="utf-8")
                mod_res = frozen_guard.check_frozen_paths(repo, team=team, baseline_path=baseline)
                self.assertFalse(mod_res["ok"])
                self.assertEqual(mod_res["violations"], ["state/cache/swift-module-cache/"])

                pcm_a.unlink()
                del_res = frozen_guard.check_frozen_paths(repo, team=team, baseline_path=baseline)
                self.assertFalse(del_res["ok"])
                self.assertEqual(del_res["violations"], ["state/cache/swift-module-cache/"])

                pcm_a.write_text("v1", encoding="utf-8")
                (cache_dir / "b.pcm").write_text("new", encoding="utf-8")
                add_res = frozen_guard.check_frozen_paths(repo, team=team, baseline_path=baseline)
                self.assertFalse(add_res["ok"])
                self.assertEqual(add_res["violations"], ["state/cache/swift-module-cache/"])

                allow_res = frozen_guard.check_frozen_paths(
                    repo, team=team, baseline_path=baseline, allow=["state/cache/swift-module-cache/"],
                )
                self.assertTrue(allow_res["ok"])

                nested = repo / "src" / "cowork" / "pill" / "nested" / "new.swift"
                nested.parent.mkdir(parents=True)
                nested.write_text("// new\n", encoding="utf-8")
                untracked_res = frozen_guard.check_frozen_paths(
                    repo, team=team, baseline_path=baseline, allow=["state/cache/swift-module-cache/"],
                )
                self.assertFalse(untracked_res["ok"])
                self.assertIn("src/cowork/pill/nested/new.swift", untracked_res["violations"])

    def test_missing_ignored_baseline_fails_closed(self) -> None:
        team = _SAMPLE_FROZEN_TEAM
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / ".gitignore").write_text("state/cache/\n", encoding="utf-8")
            cache_dir = repo / "state" / "cache" / "swift-module-cache"
            cache_dir.mkdir(parents=True)
            (cache_dir / "a.pcm").write_text("v1", encoding="utf-8")
            baseline = repo / "state" / "frozen_baseline.json"
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("COWORK_ALLOW_FROZEN", None)
                res = frozen_guard.check_frozen_paths(repo, team=team, baseline_path=baseline)
                self.assertFalse(res["ok"])
                self.assertIn("state/cache/swift-module-cache/", res["violations"])
                self.assertIn("state/cache/swift-module-cache/", res["ignored_unbaselined"])
                with patch.object(cli, "ROOT", repo), patch.object(frozen_guard, "load_team", return_value=team):
                    self.assertEqual(
                        cli.gate_main(["check-frozen", "--baseline-file", str(baseline), "--json"]),
                        1,
                    )
                    self.assertEqual(
                        cli.gate_main([
                            "check-frozen", "--baseline-file", str(baseline),
                            "--allow", "state/cache/swift-module-cache/", "--json",
                        ]),
                        0,
                    )


if __name__ == "__main__":
    unittest.main()
