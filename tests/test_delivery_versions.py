import argparse
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cowork import budget, cli, dispatch, gate, pm, reviews, router, sessions, verification
from tests._helpers import patch_unpaused_team


class VersionTests(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="codex", headless=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, COWORK_USAGE_FILE=str(self.root / "usage.jsonl")))
        self.enterContext(patch.object(pm, "ROOT", self.root))
        self.parser = argparse.ArgumentParser()
        pm.configure(self.parser)
        self.run_pm("start --task-id card --author agy_worker --reviewer codex --task-kind writing "
                    "--goal 故事 --scope 文本 --verify 核对 --stop 失败 --deliverable 正文")
        self.folder = self.root / "tasks/card"
        self.card = self.folder / "contract.json"
        self.file = self.root / "story.md"
        self.file.write_text("雨停了。")
        log = self.folder / "author.log"
        log.write_text("done")
        review = self.folder / "review.md"
        review.write_text("VERDICT: APPROVE")
        self.args = dict(task_dir=self.folder, task_id="card", author="agy_worker", reviewer="codex",
                         task_kind="writing", author_log=log, review_file=review, delivery_files=[self.file],
                         attempt_id=self.attempt("agy_ro", "author"))

    def run_pm(self, line):
        return pm.run(self.parser.parse_args(line.split()))

    def attempt(self, member="codex_ro", role="reviewer", outcome="ok", cached=False, task_id="card", **kwargs):
        aid = budget.begin_dispatch(member=member, role=role, task_id=task_id, task_kind="writing", **kwargs)
        budget.finish_dispatch(aid, outcome=outcome, cached=cached)
        return aid

    def check(self, **kwargs):
        return gate.check_delivery(**dict(self.args, **kwargs))

    def test_read_only_author_rework_and_dry_run_cli(self):
        first = self.args["attempt_id"]
        self.run_pm(f"reject --task-id card --attempt-id {first} --reason 缺段落")
        review = self.attempt(reviewed_attempt_id=first, reviewed_files=[self.file])
        with self.assertRaises(gate.GateInputError):
            self.check(reviewer_attempt_id=review, dry_run=True)
        second = self.attempt("agy_ro", "author")
        self.args["attempt_id"] = second
        self.attempt(reviewed_attempt_id=first, reviewed_files=[self.file])
        with self.assertRaisesRegex(gate.GateInputError, "reviewed_attempt_id"):
            self.check()
        latest = self.attempt(reviewed_attempt_id=second, reviewed_files=[self.file])
        ledger = budget.ledger_path()
        ledger.with_suffix(".jsonl.lock").unlink()
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        command = ["check-delivery", "--reviewer-attempt-id", latest, "--dry-run"]
        for key, value in self.args.items():
            if key != "delivery_files":
                command.extend(["--" + key.replace("_", "-"), str(value)])
        with redirect_stdout(io.StringIO()) as out:
            rc = cli.gate_main(command + ["--delivery-file", str(self.file)])
        self.assertEqual(rc, 0, out.getvalue())
        preview = json.loads(out.getvalue())
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["reviewer_attempt_id"], latest)
        self.assertEqual(preview, self.check(dry_run=True))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        result = self.check()
        snapshot = budget.ledger_snapshot()
        self.assertEqual(snapshot["attempts"][0]["access"], "read-only")
        event = snapshot["acceptances"][-1]
        self.assertEqual(event["source_attempt_id"], second)
        self.assertEqual(event["reviewer_attempt_id"], latest)
        self.assertEqual(event["delivery_sha256"], result["delivery_sha256"])
        self.assertEqual(result["delivery_sha256"], snapshot["attempts"][-1]["reviewed_files_sha256"])
        self.assertEqual(len(snapshot["acceptances"]), 2)
        with self.assertRaises(gate.GateInputError):
            self.check(dry_run=True)

    def test_changed_content_and_manifest(self):
        other = self.root / "ending.md"
        other.write_text("天晴了。")
        review = self.attempt(reviewed_attempt_id=self.args["attempt_id"], reviewed_files=[other, self.file])
        with self.assertRaisesRegex(gate.GateInputError, "sha256"):
            self.check()
        self.args["delivery_files"] = [self.file, other]
        self.assertTrue(self.check(dry_run=True)["ok"])
        other.write_text("天黑了。")
        with self.assertRaisesRegex(gate.GateInputError, "sha256"):
            self.check(reviewer_attempt_id=review)
        self.assertFalse(budget.ledger_snapshot()["acceptances"])

    def bound_review(self, **kwargs):
        return self.attempt(reviewed_attempt_id=self.args["attempt_id"], reviewed_files=[self.file], **kwargs)

    def test_missing_review_bindings(self):
        for kwargs, field in ((dict(reviewed_files=[self.file]), "reviewed_attempt_id"),
                              (dict(reviewed_attempt_id=self.args["attempt_id"]), "reviewed_files_sha256")):
            rid = self.attempt(**kwargs)
            for requested in (rid, None):
                with self.subTest(field=field, requested=requested), self.assertRaisesRegex(gate.GateInputError, field):
                    self.check(reviewer_attempt_id=requested, dry_run=True)
        self.assertFalse(budget.ledger_snapshot()["acceptances"])

    def test_passed_review_cannot_be_reused(self):
        previous = self.attempt("agy_ro", "author")
        rid = self.bound_review()
        budget.record_acceptance(member="agy_worker", task_kind="writing", task_id="card", outcome="passed",
                                 attempt_id=previous, reviewer="codex", reviewer_attempt_id=rid, require_match=True)
        for requested in (rid, None):
            with self.subTest(requested=requested), self.assertRaises(gate.GateInputError):
                self.check(reviewer_attempt_id=requested, dry_run=True)
        with self.assertRaises(ValueError):
            budget.record_acceptance(member="agy_worker", task_kind="writing", task_id="card", outcome="passed",
                                     attempt_id=self.args["attempt_id"], reviewer_attempt_id=rid, require_match=True)
        self.assertEqual(len(budget.ledger_snapshot()["acceptances"]), 1)

    def test_review_during_author_work_same_second(self):
        with patch.object(budget, "_now", return_value=1700000000):
            aid = budget.begin_dispatch(member="agy_ro", task_kind="writing", task_id="card", role="author")
            self.args["attempt_id"] = aid
            rid = self.bound_review()
            self.file.write_text("作者仍在修改。")
            budget.finish_dispatch(aid)
            with self.assertRaisesRegex(gate.GateInputError, "independent"):
                self.check(reviewer_attempt_id=rid)
            self.file.write_text("雨停了。")
            with self.assertRaisesRegex(gate.GateInputError, "independent"):
                self.check()
            valid = self.bound_review()
            self.assertEqual(self.check(dry_run=True)["reviewer_attempt_id"], valid)
        rows = {a["attempt_id"]: a for a in budget.ledger_snapshot()["attempts"]}
        self.assertLess(rows[rid]["finish_seq"], rows[aid]["finish_seq"])
        self.assertLess(rows[aid]["finish_seq"], rows[valid]["start_seq"])
        self.assertEqual(rows[aid]["finish_ts"], rows[valid]["ts"])

    def test_review_timestamp_must_follow_finish(self):
        with patch.object(budget, "_now", return_value=100):
            aid = budget.begin_dispatch(member="agy_ro", task_kind="writing", task_id="card", role="author")
        self.args["attempt_id"] = aid
        with patch.object(budget, "_now", return_value=300):
            budget.finish_dispatch(aid)
        with patch.object(budget, "_now", return_value=200):
            self.bound_review()
        with self.assertRaisesRegex(gate.GateInputError, "independent"):
            self.check()

    def test_single_event_attempt_order(self):
        ok, pending, failed = budget._merge_attempts([
            dict(attempt_id="old", outcome="ok", ts="2026-12-31T10:00:00Z"),
            dict(phase="acceptance", outcome="passed"),
            dict(attempt_id="pending", phase="start", outcome="running"),
            dict(attempt_id="failed", phase="start", outcome="running"),
            dict(attempt_id="failed", phase="finish", outcome="error", ts="2026-12-31T10:01:00Z"),
        ])
        self.assertEqual((ok["start_seq"], ok["finish_seq"]), (0, 0))
        self.assertEqual((pending["start_seq"], pending["finish_seq"], pending["finish_ts"]), (2, None, None))
        self.assertEqual((failed["start_seq"], failed["finish_seq"], failed["finish_ts"]),
                         (3, 4, "2026-12-31T10:01:00Z"))

    def test_independent_review_required(self):
        with patch.object(budget, "_now", return_value=100):
            early = self.bound_review()
        for rid in (early, self.bound_review(cached=True), self.bound_review(outcome="error"),
                    self.bound_review(member="codex_rw"), self.bound_review(role="author"),
                    self.bound_review(task_id="other"), self.bound_review(member="agy_ro"),
                    self.args["attempt_id"], "missing", None):
            with self.subTest(rid=rid), self.assertRaises(gate.GateInputError):
                self.check(reviewer_attempt_id=rid)
        self.assertFalse(budget.ledger_snapshot()["acceptances"])

    def test_card_priority_and_integrity(self):
        data = json.loads(self.card.read_text())
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["checks"]["verifier"], "review_only")
        self.assertIsNone(data["route"])
        (self.folder / "brief.md").write_text("复核 deepseek")
        self.assertEqual(pm._brief_reviewer("card"), "codex")
        self.bound_review()
        self.assertTrue(self.check(dry_run=True)["ok"])
        for override in (dict(author="deepseek"), dict(reviewer="deepseek"), dict(task_id="other"),
                         dict(task_kind="planning"), dict(author_log=self.card), dict(review_file=self.card),
                         dict(delivery_files=[self.card]), dict(attempt_id=None)):
            with self.subTest(override=override), self.assertRaises(gate.GateInputError):
                self.check(**override)
        original = self.card.read_text()
        for mutation in ("{", "null", json.dumps(dict(data, roles=dict(data["roles"], reviewer="deepseek"))),
                         json.dumps(dict(data, task_id="other")), json.dumps(dict(data, review={}))):
            self.card.write_text(mutation)
            with self.assertRaises(ValueError):
                pm._brief_reviewer("card")
            with self.assertRaises(gate.GateInputError):
                self.check()
        self.card.write_text(original)
        alias = self.root / "alias"
        alias.hardlink_to(self.card)
        with self.assertRaises(gate.GateInputError):
            self.check()
        self.card.unlink()
        self.card.symlink_to(alias)
        with self.assertRaises(gate.GateInputError):
            self.check()
        self.assertFalse(budget.ledger_snapshot()["acceptances"])

    def test_contract_project_binding(self):
        self.enterContext(patch.object(verification, "ROOT", self.root))
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.run_pm(f"start --task-id code --author agy_worker --reviewer codex --task-kind code --cwd {outside} "
                    "--goal 程序 --scope 实现 --verify 测试 --stop 失败 --deliverable 源码")
        folder = self.root / "tasks/code"
        (folder / "brief.md").write_text("legacy")
        with self.assertRaisesRegex(ValueError, "external task"):
            verification._project("code", "id", False)
        (folder / "contract.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "contract.json"):
            verification._project("code", "id", False)

    def test_claude_reviewer_refuses_write_tools_before_dispatch(self):
        with patch.object(dispatch, "_run_command") as run, patch.object(reviews, "_spawn_job") as spawn:
            for member, tools in (("claude_adb", None), ("claude", ["Edit"]), ("claude", ["MultiEdit"]),
                                  ("claude", ["NotebookEdit"]), ("claude", ["Read,Write"]),
                                  ("claude", ["Bash"]), ("claude", ["Bash(git status && touch file)"])):
                args = dict(member=member, prompt="review", role="reviewer", task_kind="doc_review",
                            allowed_tools=tools, task_profile="doc_review")
                with self.subTest(member=member, tools=tools):
                    with self.assertRaises(ValueError):
                        dispatch.dispatch_cli(**args)
                    with self.assertRaises(ValueError):
                        reviews.start_job("cli", **args)
            run.assert_not_called()
            spawn.assert_not_called()
        self.assertEqual(len(budget.ledger_snapshot()["attempts"]), 1)

    def test_claude_reviewer_background_access(self):
        with patch.object(reviews, "_spawn_job", return_value=("testjob", None)), \
                patch.object(reviews, "_attach_artifacts", side_effect=lambda row, key: row):
            job = reviews.start_job("cli", member="claude", prompt="review", role="reviewer",
                                    task_kind="doc_review", task_profile="doc_review", task_id="card",
                                    reviewed_attempt_id=self.args["attempt_id"], reviewed_files=[self.file])
        self.assertIn("job_id", job, job)
        row = budget.ledger_snapshot()["attempts"][-1]
        self.assertEqual((row["member"], row["role"], row["access"]), ("claude", "reviewer", "read-only"))

    def test_claude_review_isolated_from_author_and_accepted(self):
        self.run_pm("start --task-id story --author agy_worker --reviewer claude --task-kind writing "
                    "--goal 故事 --scope 文本 --verify 核对 --stop 失败 --deliverable 正文")
        aid = self.attempt("agy_ro", "author", task_id="story")
        options = dict(cwd=str(self.root), task_id="story", task_profile="doc_review")
        review = dict(role="reviewer", task_kind="doc_review", allowed_tools=["Read", "Grep", "Glob"],
                      reviewed_attempt_id=aid, reviewed_files=[self.file])

        def execute(command, **kwargs):
            key = "--resume" if "--resume" in command else "--session-id"
            result = dict(type="result", result="VERDICT: APPROVE", session_id=command[command.index(key) + 1])
            return Mock(returncode=0, stdout=json.dumps(result), stderr="")

        with patch.object(dispatch, "resolve_bin", return_value="/fake/claude"), \
                patch.object(dispatch, "_run_command", side_effect=execute) as run:
            self.assertEqual(dispatch.dispatch_cli("claude", "write", role="author", task_kind="writing",
                                                   reviewer="deepseek", **options), "VERDICT: APPROVE")
            for _ in range(2):
                result = dispatch.dispatch_cli("claude", "review", **options, **review)
                self.assertEqual(result, "VERDICT: APPROVE")
        write, fresh, resume = [call.args[0] for call in run.call_args_list]
        self.assertEqual(write[write.index("--permission-mode") + 1], "dontAsk")
        self.assertNotIn("--disallowedTools", write)
        for command in (fresh, resume):
            self.assertEqual(command.count("--permission-mode"), 1)
            self.assertEqual(command[command.index("--permission-mode") + 1], "plan")
            self.assertEqual(command[command.index("--disallowedTools") + 1], "Write,Edit,NotebookEdit")
        self.assertNotIn("--resume", fresh)
        self.assertEqual(fresh[fresh.index("--session-id") + 1], resume[resume.index("--resume") + 1])
        self.assertNotEqual(write[write.index("--session-id") + 1], resume[resume.index("--resume") + 1])
        for rows in (sessions.list_task_sessions(task_id="story", worker="claude"), sessions.list_bindings()):
            self.assertEqual({row["mode"] for row in rows}, {"default", "read-only"})
        rows = budget.ledger_snapshot(task_id="story")["attempts"]
        self.assertEqual([a["access"] for a in rows[1:]], ["workspace-write", "read-only", "read-only"])
        self.args["review_file"].write_text(result)
        accepted = self.check(task_id="story", task_dir=self.root / "tasks/story", reviewer="claude", attempt_id=aid)
        self.assertEqual(accepted["reviewer_attempt_id"], rows[-1]["attempt_id"])

    def test_job_role_access_and_evidence(self):
        for fn, args in ((dispatch.dispatch_cli, ("agy_ro", "task")), (dispatch.dispatch_deepseek, ("task",)),
                         (reviews.start_job, ("cli",)), (reviews.start_job, ("deepseek",))):
            with self.assertRaisesRegex(ValueError, "role"):
                fn(*args, role="bad")
        with patch.object(reviews, "_spawn_job", return_value=("testjob", None)), \
                patch.object(reviews, "_attach_artifacts", side_effect=lambda row, key: row):
            for kind, kw in (("cli", dict(member="agy_ro", prompt="write")), ("deepseek", dict(task="write"))):
                job = reviews.start_job(kind, task_kind="planning", role="author", task_id="plan",
                                        task_profile="research", **kw)
                self.assertIn("job_id", job, job)
            job = reviews.start_job("deepseek", task="review", author="agy_worker", task_kind="doc_review",
                                    role="reviewer", reviewed_attempt_id=self.args["attempt_id"],
                                    reviewed_files=[self.file], task_id="card", task_profile="research")
            self.assertIn("job_id", job, job)
        rows = budget.ledger_snapshot()["attempts"]
        self.assertEqual([(r["role"], r["access"]) for r in rows],
                         [("author", "read-only")] * 3 + [("reviewer", "read-only")])
        self.assertEqual(rows[-1]["reviewed_files_sha256"], budget.delivery_digest([self.file]))
        self.assertEqual(rows[-1]["reviewed_attempt_id"], self.args["attempt_id"])


class VersionMetricsTests(unittest.TestCase):
    def test_empty(self):
        metrics = router.cost_efficiency_report(snapshot={})["version_metrics"]
        for key in ("first_pass_rate", "business_rework_rate", "reviewer_binding_rate",
                    "complete_net_input_per_passed_task"):
            self.assertIsNone(metrics[key])

    def test_categories_measured_inputs_and_review_attribution(self):
        calls, decisions = [], []
        for task, category in (("a", "business"), ("b", "env"), ("c", None), ("d", None)):
            base = dict(task_id=task, member="agy_worker", outcome="ok", role="author",
                        input_tokens=10, cached_input_tokens=7, uncached_input_tokens=3, estimated=False)
            if task != "d":
                calls.append(dict(base, attempt_id=task + "0", estimated=task == "c"))
                decisions.append(dict(source_attempt_id=task + "0", outcome="failed", category=category))
            calls.append(dict(base, attempt_id=task, input_measured=task != "b"))
            decisions.append(dict(source_attempt_id=task, outcome="passed", reviewer="codex",
                                  reviewer_attempt_id="r1" if task == "d" else None))
        for rid in ("r1", "r2"):
            calls.append(dict(base, member="codex", model=rid, role="reviewer", attempt_id=rid))
        calls.append(dict(base, task_id="pending", attempt_id="extra"))
        report = router.cost_efficiency_report(snapshot=dict(attempts=calls, acceptances=decisions))
        self.assertEqual(report["version_metrics"], dict(
            accepted_tasks=4, first_pass_tasks=1, first_pass_rate=0.25, business_rework_tasks=1,
            env_rework_tasks=1, unclassified_rework_tasks=1, business_rework_rate=0.25,
            total_passed_acceptances=4, reviewer_bound_acceptances=1, reviewer_binding_rate=0.25,
            complete_measured_passed_tasks=2, incomplete_or_estimated_tasks=2,
            complete_net_input_per_passed_task=7.5))
        self.assertEqual({r["model"]: r["passes_triggered"] for r in report["reviewer_activity_matrix"]},
                         {"r1": 1, "r2": 0})
