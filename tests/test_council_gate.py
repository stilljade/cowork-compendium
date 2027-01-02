import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cowork import auto_route, budget, cli, contract, gate, pm, quota
from tests._helpers import patch_unpaused_team


class CouncilGateTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="antigravity")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, COWORK_USAGE_FILE=str(self.root / "usage.jsonl")))
        os.environ.pop("COWORK_ACTIVE_PM", None)
        self.enterContext(patch.object(pm, "ROOT", self.root))
        self.enterContext(patch.object(cli, "ROOT", self.root))

    def command(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            rc = cli.main(list(args))
        return rc, json.loads(out.getvalue())

    def test_isolated_research_routing(self):
        team = auto_route.config.load_team()
        team["review_candidates"] = ["antigravity", "codex", "claude", "deepseek", "grok", "aws_quick"]
        with patch.object(auto_route.config, "load_team", return_value=team):
            quota.set_cooldown("deepseek", "2099-01-01T00:00:00+08:00")
            for risk, profile, crisis, seats, reason in (
                ("high", "extract", False, 2, "high_risk_or_critical_profile"),
                ("low", "extract", True, 3, "crisis"),
                ("high", "decision", False, 3, "high_risk_decision"),
                ("low", "architecture", False, 2, "high_risk_or_critical_profile"),
            ):
                with self.subTest(risk=risk, profile=profile, crisis=crisis):
                    flags = ["--crisis"] if crisis else []
                    rc, result = self.command(
                        "pm", "decide", "--json", "--task-kind", "research", "--task-profile", profile,
                        "--risk", risk, "--verifiability", "strong", "--isolated", *flags,
                    )
                    self.assertEqual(rc, 0, result)
                    self.assertEqual(result["mode"], "quality")
                    self.assertIn(result["execution"], ("team", "pm_author"))
                    self.assertTrue(result["requires_review"])
                    self.assertTrue(result["requires_council"])
                    self.assertEqual((result["min_council_seats"], result["council_reason"]), (seats, reason))
                    self.assertEqual(result["recommended_council_members"], ["codex", "grok", "aws_quick"][:seats])
            critical = auto_route.decide("second_opinion", "extract", "low", "strong", isolated=True)
            self.assertEqual((critical["council_reason"], critical["min_council_seats"]), ("second_opinion", 2))
            small = auto_route.decide("code", "simple_fix", "low", "strong", isolated=True)
            self.assertEqual(small["execution"], "solo")
            self.assertFalse(small["requires_council"])
            self.assertEqual(small["min_council_seats"], 0)
            self.assertIsNone(small["council_reason"])
            self.assertEqual(small["recommended_council_members"], [])

    def start(self, task, *flags, author="agy_worker"):
        return self.command(
            "pm", "start", "--json", "--task-id", task, "--author", author, "--reviewer", "codex",
            "--task-kind", "research", "--goal", "复现", "--scope", "只读", "--deliverable", "报告",
            "--verify", "核对", "--stop", "失败", *flags,
        )

    def test_card_council_and_brief_agree(self):
        for i, (flags, seats, reason) in enumerate((
            ([], None, None),
            (["--crisis"], 3, "crisis"),
            (["--min-council-seats", "2"], 2, "explicit"),
            (["--crisis", "--min-council-seats", "2"], 3, "crisis"),
            (["--crisis", "--min-council-seats", "4"], 4, "crisis"),
        )):
            task = f"card-{i}"
            rc, result = self.start(task, *flags)
            self.assertEqual(rc, 0, result)
            folder = self.root / "tasks" / task
            data = contract.read(folder)
            brief = Path(result["brief"]).read_text(encoding="utf-8")
            if seats is None:
                self.assertNotIn("council", data)
                self.assertNotIn("## 合议要求", brief)
            else:
                self.assertEqual(data["council"], dict(required=True, min_seats=seats, reason=reason))
                self.assertIn(f"## 合议要求\n至少 {seats} 席跨家族独立复核。原因：{reason}。", brief)
        rc, result = self.start("invalid", "--min-council-seats", "1")
        self.assertEqual(rc, 1, result)
        self.assertFalse((self.root / "tasks" / "invalid").exists())

    def test_high_risk_start_writes_council(self):
        rc, result = self.start(
            "high-risk", "--task-profile", "extract", "--risk", "high",
            "--verifiability", "strong", "--isolated",
        )
        self.assertEqual(rc, 0, result)
        folder = self.root / "tasks" / "high-risk"
        data = contract.read(folder)
        brief = Path(result["brief"]).read_text(encoding="utf-8")
        self.assertEqual(data["council"], dict(required=True, min_seats=2, reason="high_risk_or_critical_profile"))
        self.assertIn("## 合议要求\n至少 2 席跨家族独立复核。原因：high_risk_or_critical_profile。", brief)
        route = dict(pm="antigravity", author="agy_worker", reviewer="codex", member="agy_worker",
                     task_kind="research", cwd=str(self.root), channel="agy_ro",
                     mode="quality", reason_code="test", reason="fixture")
        with patch.object(auto_route, "select_route", return_value=route):
            rc, result = self.start(
                "high-risk-auto", "--task-profile", "extract", "--risk", "high",
                "--verifiability", "strong", "--isolated", author="auto",
            )
        self.assertEqual(rc, 0, result)
        auto = contract.read(self.root / "tasks" / "high-risk-auto")
        self.assertEqual(auto["council"], dict(required=True, min_seats=2, reason="high_risk_or_critical_profile"))
        rc, result = self.start("plain-author")
        self.assertEqual(rc, 0, result)
        self.assertNotIn("council", contract.read(self.root / "tasks" / "plain-author"))

    def test_auto_start_crisis_never_uses_solo_shortcut(self):
        route = dict(pm="antigravity", author="agy_worker", reviewer="codex", member="agy_worker",
                     task_kind="research", cwd=str(self.root), channel="agy_ro",
                     mode="quality", reason_code="test", reason="fixture")
        with patch.object(auto_route, "select_route", return_value=route) as select:
            rc, result = self.start("auto", "--crisis", "--mode", "economy", "--task-profile", "extract",
                                    "--risk", "low", "--verifiability", "strong", "--isolated", author="auto")
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["status"], "planned")
        self.assertEqual(select.call_args.kwargs["mode"], "quality")
        self.assertEqual(contract.read(self.root / "tasks" / "auto")["council"]["min_seats"], 3)

    def test_malformed_council_contracts_are_rejected(self):
        rc, result = self.start("malformed")
        self.assertEqual(rc, 0, result)
        folder = self.root / "tasks" / "malformed"
        path = folder / "contract.json"
        base = contract.read(folder)
        good = dict(required=True, min_seats=2, reason="explicit")
        for council in (None, [], {}, dict(good, required=False), dict(good, required=1),
                        dict(good, min_seats=True), dict(good, min_seats=1), dict(good, min_seats=2.0),
                        dict(good, reason=1), dict(good, reason=" "), dict(good, extra=True),
                        dict(good, reason="forged"), dict(good, reason="crisis"),
                        dict(good, min_seats=2, reason="high_risk_decision")):
            with self.subTest(council=council):
                data = dict(base, council=council)
                path.write_text(json.dumps(dict(data, sha256=contract._digest(data))), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "invalid contract.json council"):
                    contract.read(folder)

    def delivery(self, minimum, *, bind_extra=True):
        self._delivery_seq = getattr(self, "_delivery_seq", 0) + 1
        task = f"delivery-{minimum}-{self._delivery_seq}"
        rc, result = self.start(task, "--min-council-seats", str(minimum))
        self.assertEqual(rc, 0, result)
        folder = self.root / "tasks" / task
        log = folder / "author.log"
        log.write_text("调研已完成", encoding="utf-8")
        primary = self.receipt(folder / "review.md")
        artifact = folder / "report.md"
        artifact.write_text("调研结论", encoding="utf-8")
        attempt = budget.begin_dispatch(member="agy_ro", role="author", task_id=task, task_kind="research")
        budget.finish_dispatch(attempt)
        review_attempt = budget.begin_dispatch(member="codex_ro", role="reviewer", task_id=task,
                                               task_kind="research", reviewed_attempt_id=attempt,
                                               reviewed_files=[artifact])
        budget.finish_dispatch(review_attempt)
        if bind_extra:
            for member in ("deepseek_ro", "grok_ro"):
                extra_attempt = budget.begin_dispatch(member=member, role="reviewer", task_id=task,
                                                      task_kind="research", reviewed_attempt_id=attempt,
                                                      reviewed_files=[artifact])
                budget.finish_dispatch(extra_attempt)
        return dict(task_dir=folder, author="agy_worker", reviewer="codex", author_log=log, review_file=primary,
                    task_kind="research", attempt_id=attempt, reviewer_attempt_id=review_attempt,
                    delivery_files=[artifact])

    def receipt(self, path, text="VERDICT: APPROVE\n"):
        path.write_text(text, encoding="utf-8")
        return path

    def gate_cli(self, delivery, *reviews):
        args = ["gate", "check-delivery", "--dry-run"]
        for key, value in delivery.items():
            if key == "delivery_files":
                for path in value:
                    args.extend(("--delivery-file", str(path)))
            else:
                args.extend(("--" + key.replace("_", "-"), str(value)))
        for review in reviews:
            args.extend(("--council-review", review))
        return self.command(*args)

    def test_delivery_gate_fails_closed_and_allows_retry(self):
        for minimum in (2, 3):
            with self.subTest(minimum=minimum):
                delivery = self.delivery(minimum)
                folder = delivery["task_dir"]
                extra = self.receipt(folder / "extra:ok.md")
                third = self.receipt(folder / "third.md")
                duplicate = folder / "hardlink.md"
                duplicate.hardlink_to(delivery["review_file"])
                duplicate_extra = folder / "hardlink-extra.md"
                duplicate_extra.hardlink_to(extra)
                symlink = folder / "linked.md"
                symlink.symlink_to(extra)
                empty = self.receipt(folder / "empty.md", "")
                rejected = self.receipt(folder / "rejected.md", "VERDICT: APPROVED\nVERDICT: REJECTED\n")
                unsigned = self.receipt(folder / "unsigned.md", "No verdict")
                denied = [
                    ((), "requires at least"),
                    ((f"claude:{extra}", f"grok:{third}"), "same-family"),
                    ((f"antigravity:{extra}", f"grok:{third}"), "same-family"),
                    ((f"deepseek:{extra}", f"deepseek_ro:{third}"), "same-family"),
                    ((f"deepseek:{duplicate}", f"grok:{third}"), "different files"),
                    ((f"deepseek:{extra}", f"grok:{duplicate_extra}"), "different files"),
                    ((f"deepseek:{symlink}", f"grok:{third}"), "non-symlink"),
                    ((f"deepseek:{empty}", f"grok:{third}"), "nonempty"),
                    ((f"deepseek:{rejected}", f"grok:{third}"), "REJECTED"),
                    ((f"deepseek:{unsigned}", f"grok:{third}"), "explicit approving VERDICT"),
                    ((f"deepseek:{delivery['author_log']}", f"grok:{third}"), "different files"),
                    ((f"deepseek:{folder / 'brief.md'}", f"grok:{third}"), "different files"),
                    ((f"unknown:{extra}", f"grok:{third}"), "unknown member"),
                    (("deepseek", f"grok:{third}"), "MEMBER:PATH"),
                ]
                if minimum == 3:
                    denied.append(((f"deepseek:{extra}",), "requires at least 3"))
                for reviews, reason in denied:
                    with self.subTest(reviews=reviews):
                        rc, result = self.gate_cli(delivery, *reviews)
                        self.assertEqual(rc, 1, result)
                        self.assertIn(reason, result["reason"])
                        with self.assertRaisesRegex(gate.GateInputError, reason):
                            gate.check_delivery(**delivery, council_reviews=reviews)
                team = gate.load_team()
                team["members"]["deepseek"]["paused"] = True
                with self.assertRaisesRegex(gate.GateInputError, "paused"):
                    gate.check_delivery(**delivery, council_reviews=[f"deepseek:{extra}", f"grok:{third}"], team=team)
                self.assertEqual(budget.ledger_snapshot(task_id=folder.name)["acceptances"], [])
                reviews = [f"deepseek:{extra}", f"grok:{third}"][:minimum - 1]
                rc, result = self.gate_cli(delivery, *reviews)
                self.assertEqual(rc, 0, result)
                seats = ["codex", "deepseek", "grok"][:minimum]
                self.assertEqual(result["council_seats"], seats)
                self.assertEqual(gate.check_delivery(**delivery, council_reviews=reviews)["council_seats"], seats)
                self.assertEqual(len(budget.ledger_snapshot(task_id=folder.name)["acceptances"]), 1)
                self.assertEqual(len(result["council_reviewer_attempt_ids"]), minimum - 1)

    def test_brief_council_blocks_missing_or_stripped_contract(self):
        delivery = self.delivery(2)
        folder = delivery["task_dir"]
        extra = self.receipt(folder / "deepseek.md")
        (folder / "contract.json").unlink()
        with self.assertRaisesRegex(gate.GateInputError, "requires contract.json"):
            gate.check_delivery(**delivery, council_reviews=[f"deepseek:{extra}"], dry_run=True)
        delivery = self.delivery(3)
        folder = delivery["task_dir"]
        extra = self.receipt(folder / "deepseek.md")
        third = self.receipt(folder / "grok.md")
        path = folder / "contract.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw.pop("sha256")
        raw.pop("council")
        path.write_text(json.dumps(dict(raw, sha256=contract._digest(raw)), ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        with self.assertRaisesRegex(gate.GateInputError, "council requirement mismatch"):
            gate.check_delivery(**delivery, council_reviews=[f"deepseek:{extra}", f"grok:{third}"], dry_run=True)
        rc, result = self.gate_cli(delivery, f"deepseek:{extra}", f"grok:{third}")
        self.assertEqual(rc, 1, result)
        self.assertIn("council requirement mismatch", result["reason"])

    def test_council_seat_capability_and_strict_binding(self):
        delivery = self.delivery(2)
        folder = delivery["task_dir"]
        extra = self.receipt(folder / "extra.md")
        with self.assertRaisesRegex(gate.GateInputError, "can_review=false"):
            gate.check_delivery(**delivery, council_reviews=[f"codebuddy:{extra}"], dry_run=True)
        rc, result = self.gate_cli(delivery, f"codebuddy:{extra}")
        self.assertEqual(rc, 1, result)
        self.assertIn("can_review=false", result["reason"])
        forged = self.delivery(2, bind_extra=False)
        folder = forged["task_dir"]
        extra = self.receipt(folder / "deepseek.md")
        with self.assertRaisesRegex(gate.GateInputError, "missing independent read-only reviewer attempt"):
            gate.check_delivery(**forged, council_reviews=[f"deepseek:{extra}"], dry_run=True)
        artifact = forged["delivery_files"][0]
        real = budget.begin_dispatch(member="deepseek_ro", role="reviewer", task_id=folder.name,
                                     task_kind="research", reviewed_attempt_id=forged["attempt_id"],
                                     reviewed_files=[artifact])
        budget.finish_dispatch(real)
        passed = gate.check_delivery(**forged, council_reviews=[f"deepseek:{extra}"], dry_run=True)
        self.assertEqual(passed["council_seats"], ["codex", "deepseek"])
        self.assertEqual(passed["council_reviewer_attempt_ids"], [real])

    def test_council_acceptance_persists_ids_and_blocks_reuse(self):
        delivery = self.delivery(2)
        folder = delivery["task_dir"]
        extra = self.receipt(folder / "deepseek.md")
        passed = gate.check_delivery(**delivery, council_reviews=[f"deepseek:{extra}"])
        acceptances = budget.ledger_snapshot(task_id=folder.name)["acceptances"]
        self.assertEqual(len(acceptances), 1)
        self.assertEqual(acceptances[0]["council_reviewer_attempt_ids"], passed["council_reviewer_attempt_ids"])
        self.assertEqual(
            gate._consumed_review_ids(acceptances),
            {passed["reviewer_attempt_id"], *passed["council_reviewer_attempt_ids"]},
        )
        extra_id = passed["council_reviewer_attempt_ids"][0]
        for dry_run in (True, False):
            with self.subTest(path="direct", dry_run=dry_run):
                with self.assertRaises(gate.GateInputError):
                    gate.check_delivery(**delivery, council_reviews=[f"deepseek:{extra}"], dry_run=dry_run)
        artifact = delivery["delivery_files"][0]
        attempt2 = budget.begin_dispatch(member="agy_ro", role="author", task_id=folder.name, task_kind="research")
        budget.finish_dispatch(attempt2)
        review2 = budget.begin_dispatch(member="codex_ro", role="reviewer", task_id=folder.name,
                                        task_kind="research", reviewed_attempt_id=attempt2,
                                        reviewed_files=[artifact])
        budget.finish_dispatch(review2)
        reused_extra = dict(delivery, attempt_id=attempt2, reviewer_attempt_id=review2)
        reused_primary = dict(delivery, attempt_id=attempt2, reviewer_attempt_id=extra_id)
        for dry_run in (True, False):
            with self.subTest(path="extra", dry_run=dry_run):
                with self.assertRaises(gate.GateInputError):
                    gate.check_delivery(**reused_extra, council_reviews=[f"deepseek:{extra}"], dry_run=dry_run)
            with self.subTest(path="primary", dry_run=dry_run):
                with self.assertRaises(gate.GateInputError):
                    gate.check_delivery(**reused_primary, council_reviews=[f"deepseek:{extra}"], dry_run=dry_run)
        self.assertEqual(len(budget.ledger_snapshot(task_id=folder.name)["acceptances"]), 1)
        with self.assertRaisesRegex(ValueError, "reviewer_attempt_id already accepted"):
            budget.record_acceptance(member="agy_worker", task_kind="research", outcome="passed",
                                     reviewer="codex", reviewer_attempt_id=extra_id)
        with self.assertRaisesRegex(ValueError, "council reviewer_attempt_id already accepted"):
            budget.record_acceptance(member="agy_worker", task_kind="research", outcome="passed",
                                     reviewer="codex", reviewer_attempt_id="fresh-primary",
                                     council_reviewer_attempt_ids=[extra_id])

    def test_record_acceptance_rejects_invalid_council_ids(self):
        args = dict(member="agy_worker", task_kind="research", outcome="passed", reviewer="codex",
                    reviewer_attempt_id="R1")
        for bad in ("C1", b"C1", ["C1", "C1"], ["R1"], [""], [1], ["C1", ""], {"C1"}):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "invalid council_reviewer_attempt_ids"):
                    budget.record_acceptance(**args, council_reviewer_attempt_ids=bad)
        self.assertEqual(budget.ledger_snapshot()["acceptances"], [])
        budget.record_acceptance(**args, council_reviewer_attempt_ids=[])
        event = budget.ledger_snapshot()["acceptances"][-1]
        self.assertIsNone(event["council_reviewer_attempt_ids"])
        self.assertEqual(budget.consumed_review_ids([event]), {"R1"})

    def test_rule_sources_within_character_limit_and_team_routing_in_sync(self):
        sources = ("AGENTS.md", ".agents/skills/code-first-ops/SKILL.md")
        self.assertLess(sum(len((ROOT / name).read_text(encoding="utf-8")) for name in sources), 3000)
        check = subprocess.run([sys.executable, "-B", "tools/sync_code_first_skill.py", "--check"],
                               cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
