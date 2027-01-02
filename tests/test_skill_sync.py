"""Anti-drift tests for .agents/skills/code-first-ops/SKILL.md vs config/team.json."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.sync_code_first_skill import (  # noqa: E402
    DEFAULT_SKILL_PATH,
    DEFAULT_TEAM_PATH,
    END_MARKER,
    START_MARKER,
    check_all_skills_sync,
    check_skill_sync,
    load_team_config,
    render_team_routing_block,
)


def _strip_managed_block(skill_text: str) -> str:
    start_idx = skill_text.index(START_MARKER)
    end_idx = skill_text.index(END_MARKER) + len(END_MARKER)
    return skill_text[:start_idx] + skill_text[end_idx:]


class TestCodeFirstSkillSync(unittest.TestCase):
    def setUp(self) -> None:
        self.team = load_team_config(DEFAULT_TEAM_PATH)
        self.skill_text = DEFAULT_SKILL_PATH.read_text(encoding="utf-8")

    def test_rule_wall_size(self):
        self.assertLessEqual(len((REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")) + len(self.skill_text), 850)

    def test_skill_is_in_sync_with_team_json(self) -> None:
        ok, detail = check_skill_sync(self.skill_text, self.team)
        self.assertTrue(ok, msg=f"SKILL.md drifted from config/team.json:\n{detail}")

    def test_detects_channel_routing_code_drift(self) -> None:
        mutated = copy.deepcopy(self.team)
        mutated["channel_routing"]["code"] = ["codex_rw"]
        ok, detail = check_skill_sync(self.skill_text, mutated)
        self.assertFalse(ok)
        self.assertIn("channel_routing", detail)
        self.assertNotIn("codex_rw", detail)

    def test_detects_pausing_active_member_drift(self) -> None:
        mutated = copy.deepcopy(self.team)
        active_id = next(
            (
                mid
                for mid, info in mutated["members"].items()
                if isinstance(info, dict) and info.get("paused") is not True
            ),
            None,
        )
        self.assertIsNotNone(active_id, msg="Expected at least one active member in team.json")
        mutated["members"][active_id]["paused"] = True
        mutated["members"][active_id]["paused_reason"] = "临时停用测试"
        ok, detail = check_skill_sync(self.skill_text, mutated)
        self.assertFalse(ok)
        self.assertIn(f"members.{active_id}", detail)

    def test_detects_unpausing_member_drift_without_member_coupling(self) -> None:
        # Independent fixture guarantees unpause detection regardless of live team.json pause state.
        base_team = {
            "pm": "alpha",
            "members": {
                "alpha": {"name": "Alpha", "family": "gpt"},
                "beta": {
                    "name": "Beta",
                    "family": "deepseek",
                    "paused": True,
                    "paused_reason": "维护暂停",
                },
            },
            "review_candidates": ["alpha", "beta"],
            "channel_routing": {"code": ["alpha_rw"]},
        }
        synthetic_skill = f"# Header\n\n{render_team_routing_block(base_team)}\n\n# Footer\n"
        ok_initial, _ = check_skill_sync(synthetic_skill, base_team)
        self.assertTrue(ok_initial)

        unpaused_fixture = copy.deepcopy(base_team)
        unpaused_fixture["members"]["beta"]["paused"] = False
        ok_after, detail_after = check_skill_sync(synthetic_skill, unpaused_fixture)
        self.assertFalse(ok_after)
        self.assertTrue(detail_after)

        # Also dynamically flip any currently paused member in live config/team.json when present.
        mutated_live = copy.deepcopy(self.team)
        paused_id = next(
            (
                mid
                for mid, info in mutated_live["members"].items()
                if isinstance(info, dict) and info.get("paused") is True
            ),
            None,
        )
        if paused_id is not None:
            mutated_live["members"][paused_id]["paused"] = False
            ok_live, detail_live = check_skill_sync(self.skill_text, mutated_live)
            self.assertFalse(ok_live)
            self.assertTrue(detail_live)

    def test_no_obsolete_routing_or_member_hardcoding_outside_managed_block(self) -> None:
        unmanaged_text = _strip_managed_block(self.skill_text)
        forbidden_snippets = [
            "`code`/`script` 走 `codex_rw`",
            "当前 `pm=codex`，`claude` 停用中",
            "由 `gemini_pi` 主写",
            "由 gemini_pi 主写",
            "并行派发 `claude` + `codex`",
            "并行派发 claude + codex",
            "`claude` 与 `codex` 定位对等可按额度互换",
        ]
        for snippet in forbidden_snippets:
            self.assertNotIn(snippet, unmanaged_text)

    def test_render_block_contains_markers_and_key_fields(self) -> None:
        rendered = render_team_routing_block(self.team)
        self.assertTrue(rendered.startswith(START_MARKER))
        self.assertTrue(rendered.endswith(END_MARKER))
        self.assertIn("manage.py guide --json", rendered)
        self.assertIn("team.json 指纹 ", rendered)
        self.assertLessEqual(len(rendered), 180)

    def test_detects_low_quota_and_pm_direct_author_drift(self) -> None:
        mutated_quota = copy.deepcopy(self.team)
        mutated_quota["members"]["codex"]["quota_status"] = "low"
        mutated_quota["members"]["codex"]["quota_note"] = "临时额度偏紧"
        ok_quota, detail_quota = check_skill_sync(self.skill_text, mutated_quota)
        self.assertFalse(ok_quota)
        self.assertIn("members.codex", detail_quota)

        mutated_pm = copy.deepcopy(self.team)
        mutated_pm["policies"]["pm_direct_author_by_main_cli"]["antigravity"] = "antigravity"
        ok_pm, detail_pm = check_skill_sync(self.skill_text, mutated_pm)
        self.assertFalse(ok_pm)
        self.assertIn("policies.pm_direct_author_by_main_cli", detail_pm)

    def test_forbid_caller_timeout_policy_and_drift_detection(self) -> None:
        self.assertIs(self.team["policies"]["forbid_caller_timeout_sec"], True)
        mutated = copy.deepcopy(self.team)
        mutated["policies"]["forbid_caller_timeout_sec"] = False
        ok, detail = check_skill_sync(self.skill_text, mutated)
        self.assertFalse(ok)
        self.assertIn("policies.forbid_caller_timeout_sec", detail)

    def test_check_all_skills_sync(self) -> None:
        ok, errors = check_all_skills_sync(REPO_ROOT, self.team)
        self.assertTrue(ok, msg="\n".join(errors))
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir(parents=True)
            (root / ".agents" / "skills" / "code-first-ops").mkdir(parents=True)
            (root / ".agents" / "skills" / "code-first-ops" / "SKILL.md").write_text(
                self.skill_text, encoding="utf-8",
            )
            (root / "config" / "guide.json").write_text(
                '{"sections":[{"title":"t","items":["无缺陷仅回 `APPROVE`"]}]}',
                encoding="utf-8",
            )
            bad_ok, bad_errors = check_all_skills_sync(root, self.team)
            self.assertFalse(bad_ok)
            self.assertTrue(any("guide.json" in err for err in bad_errors))


if __name__ == "__main__":
    unittest.main()
