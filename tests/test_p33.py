import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cowork import budget, cli, dispatch, gate, monitor, pm, quota, reviews, router, sessions, verification
from tests._helpers import patch_unpaused_team
from tests.test_runner_verification import isolated_runner


class TriageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, COWORK_USAGE_FILE=str(self.root / "usage.jsonl"),
                                     COWORK_PROVIDER_QUOTA_CACHE=str(self.root / "provider.json")))
        os.environ.pop("COWORK_ACTIVE_PM", None)
        patch_unpaused_team(self, pm="codex", headless=True)
        for mod in (pm, gate, cli):
            self.enterContext(patch.object(mod, "ROOT", self.root))
        self.folder = self.root / "tasks/story"
        self.story = self.root / "story.md"
        self.story.write_text("雨停了。")
        self.run_args = ["run", "--task-id", "story", "--prompt", "写作", "--json"]
        self.create = ["--task-kind", "writing", "--task-profile", "copy", "--goal", "故事",
                       "--scope", "文本", "--deliverable", "正文", "--verify", "核对", "--stop", "完成"]

    def invoke(self, args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(args), code, out.getvalue())
        return json.loads(out.getvalue())

    def test_run_status_accept(self):
        self.assertFalse(self.invoke(self.run_args + self.create + ["--dry-run"])["dispatched"])
        self.assertFalse(self.folder.exists())
        run = self.invoke(self.run_args + self.create)
        self.assertEqual(run["author"], "codex")
        self.assertEqual(self.invoke(self.run_args + ["--dry-run"])["reviewer"], run["reviewer"])
        self.assertNotIn("board", self.invoke(["status", "--json"]))
        aid = run["attempt_id"]
        monitor.record_run_start(aid, task_id="story", member="codex", pid=os.getpid())
        status = self.invoke(["status", "--task-id", "story", "--json"])
        self.assertEqual(status["board"][0]["task_id"], "story")
        self.assertEqual(status["monitor"][0]["attempt_id"], aid)
        budget.finish_dispatch(aid)
        rid = budget.begin_dispatch(member=run["reviewer"], role="reviewer", access="read-only", task_id="story",
                                    task_kind="doc_review", reviewed_attempt_id=aid, reviewed_files=[self.story])
        budget.finish_dispatch(rid)
        log, review = self.folder / "author.log", self.folder / "review.md"
        log.write_text("done")
        review.write_text("VERDICT: APPROVE")
        args = ["accept", "--task-id", "story", "--attempt-id", aid, "--reviewer-attempt-id", rid,
                "--author-log", str(log), "--review-file", str(review), "--delivery-file", str(self.story), "--json"]
        with patch.object(verification, "run", return_value={"ok": False}) as verify:
            self.assertFalse(self.invoke(args + ["--run-check"], 1)["ok"])
            verify.assert_called_once_with([(("story", aid), [str(self.story)])])
        self.assertTrue(self.invoke(args + ["--dry-run"])["dry_run"])
        self.assertFalse(budget.ledger_snapshot()["acceptances"])
        self.assertEqual(self.invoke(args)["reviewer_attempt_id"], rid)
        self.assertFalse(self.invoke(args, 1)["ok"])

    def test_accept_reads_legacy_dash_prefixed_job_ids(self):
        self.invoke(self.run_args + self.create)
        author, reviewer = "-3LXauthor", "-4LXreview"
        by_job = {
            author: {"attempt_id": "author-attempt", "output_file": str(self.folder / "author.log")},
            reviewer: {"attempt_id": "review-attempt", "output_file": str(self.folder / "review.md")},
        }
        args = ["accept", "--task-id", "story", "--author-job-id", author, "--review-job-id", reviewer,
                "--delivery-file", str(self.story), "--dry-run", "--json"]
        with patch.object(reviews, "read_job_metadata", side_effect=by_job.__getitem__) as read, \
             patch.object(gate, "check_delivery", return_value={"ok": True}) as check:
            self.assertTrue(self.invoke(args)["ok"])
        self.assertEqual([call.args[0] for call in read.call_args_list], [author, reviewer])
        self.assertEqual(check.call_args.kwargs["attempt_id"], "author-attempt")
        self.assertEqual(check.call_args.kwargs["reviewer_attempt_id"], "review-attempt")

    def test_spawned_job_id_starts_with_alphanumeric(self):
        with patch.object(reviews, "STATE_DIR", self.root / "reviews"), \
             patch.object(reviews.secrets, "token_urlsafe", return_value="-legacy-token"), \
             patch.object(reviews.subprocess, "Popen") as launch, \
             patch.object(reviews, "_ps", return_value=""):
            launch.return_value.pid = os.getpid()
            key, error = reviews._spawn_job({"kind": "cli"}, None)
            meta = reviews.read_job_metadata(key)
        self.assertIsNone(error)
        self.assertRegex(key, r"^[A-Za-z0-9]")
        self.assertEqual(launch.call_args.args[0][-1], key)
        self.assertEqual(meta["job_id"], key)

    def test_accept_issues_bound_receipt(self):
        files = [self.root / "one.py", self.root / "two.py"]
        for f in files:
            f.write_text("value = 1")
        run = self.invoke(self.run_args + ["--task-kind", "code", "--task-profile", "development",
                                         "--goal", "实现", "--scope", "代码", "--deliverable", "源码",
                                         "--verify", "测试", "--stop", "通过"])
        aid = run["attempt_id"]
        budget.finish_dispatch(aid)
        rid = budget.begin_dispatch(member=run["reviewer"], role="reviewer", access="read-only", task_id="story",
                                    task_kind="code", reviewed_attempt_id=aid, reviewed_files=files)
        budget.finish_dispatch(rid)
        log, review = self.folder / "author.log", self.folder / "review.md"
        log.write_text("done")
        review.write_text("VERDICT: APPROVE")
        isolated_runner(self, self.root)
        (self.root / "brief.md").write_text("probe")
        args = ["accept", "--task-id", "story", "--attempt-id", aid, "--reviewer-attempt-id", rid,
                "--author-log", str(log), "--review-file", str(review), "--delivery-file", str(files[0]),
                "--delivery-file", str(files[1]), "--json", "--dry-run"]
        self.assertTrue(self.invoke(args + ["--run-check"])["ok"])
        receipt, = verification._STORE.glob("*.json")
        with patch.object(verification, "run", side_effect=AssertionError):
            self.assertTrue(self.invoke(args + ["--run-check", "--verify-evidence", str(receipt)])["ok"])
            files[0].write_text("value = 2")
            self.assertFalse(self.invoke(args + ["--verify-evidence", str(receipt)], 1)["ok"])

    def test_pre_review(self):
        self.invoke(self.run_args + self.create)
        log = self.folder / "log"
        log.write_text("done")
        args = ["gate", "pre-review", "--task-dir", str(self.folder), "--task-id", "story",
                "--author-log", str(log), "--delivery-file", str(self.story)]
        self.assertTrue(self.invoke(args)["ok"])
        for filename, content in (("bad.py", "if :"), ("bad.json", "{"), ("bad.py", "x = 1  # explanation"),
                                  ("config/team.json", "{}"), ("config/guide.json", "{}")):
            file = self.root / filename
            file.parent.mkdir(exist_ok=True)
            file.write_text(content)
            result = self.invoke(args + ["--delivery-file", str(file)], 1)
            self.assertIn(filename, str(result["failures"]))
        brief = self.folder / "brief.md"
        self.assertFalse(gate.check_pre_review(self.folder, author_log=brief)["ok"])
        log.write_text(" ")
        self.assertFalse(self.invoke(args, 1)["ok"])
        log.write_text("ok")
        for name in ("brief.md", "contract.json"):
            file = self.folder / name
            copy = self.root / name
            os.link(file, copy)
            self.assertFalse(self.invoke(args, 1)["ok"])
            file.unlink()
            file.symlink_to(copy)
            self.assertFalse(self.invoke(args, 1)["ok"])
            file.unlink()
            copy.rename(file)
        brief.write_text("tampered")
        self.assertFalse(self.invoke(args, 1)["ok"])

    def test_pre_review_missing_and_duplicate_inputs(self):
        self.invoke(self.run_args + self.create)
        log = self.folder / "log"
        log.write_text("done")
        args = ["gate", "pre-review", "--task-dir", str(self.folder), "--json"]
        author = ["--author-log", str(log)]
        delivery = ["--delivery-file", str(self.story)]
        for flags in ([], author, delivery, author + delivery * 2):
            with self.subTest(flags=flags):
                result = self.invoke(args + flags, 1)
                self.assertFalse(result["ok"])
                self.assertTrue(result["failures"])

    def test_pre_review_legacy_task_kind(self):
        self.folder.mkdir(parents=True)
        log = self.folder / "log"
        log.write_text("done")
        brief = self.folder / "brief.md"
        for kind in ("code", "script", "writing", "novel_writing", "research", "unknown"):
            brief.write_text(f"# t\n{kind}\nPM a · 主写 b · 复核 c\n")
            for files in (None, [], [self.story], [self.story, self.story]):
                with self.subTest(kind=kind, files=files):
                    result = gate.check_pre_review(self.folder, author_log=log, delivery_files=files)
                    expected = kind != "unknown" and (len(files or []) == 1 or (kind == "research" and not files))
                    self.assertEqual(result["ok"], expected, result)
                    self.assertEqual(bool(result["failures"]), not expected)
        brief.write_text("# t\ncode\nPM a · 主写 b · 复核 c\n")
        result = gate.check_pre_review(self.folder)
        self.assertFalse(result["ok"])
        self.assertIn("author_log", str(result["failures"]))
        self.assertIn("--delivery-file", str(result["failures"]))

    def test_pre_review_rejects_linked_evidence_and_deliveries(self):
        self.invoke(self.run_args + self.create)
        log = self.folder / "log"
        log.write_text("done")
        link = self.root / "link.md"
        for target in (log, self.story):
            for create in (link.symlink_to, link.hardlink_to):
                with self.subTest(target=target, create=create):
                    create(target)
                    result = gate.check_pre_review(self.folder, author_log=link if target == log else log,
                                                   delivery_files=[link if target == self.story else self.story])
                    link.unlink()
                    self.assertFalse(result["ok"])
                    self.assertTrue(result["failures"])

    def local_fix(self, model, effort, profile, worker="codex_rw"):
        sessions.set_active_main(("antigravity", "test"))
        member = worker.removesuffix("_rw")
        task = f"fix-{model}-{effort}"
        aid = budget.begin_dispatch(member=member, worker=worker, task_kind="code", task_id=task, role="author")
        budget.finish_dispatch(aid)
        budget.record_acceptance(member=member, task_kind="code", task_id=task, attempt_id=aid, outcome="failed",
                                 category="business", rework_type="local_fix", require_match=True)
        sessions.record_task_session(task, member=worker, worker_member=member, protocol=member,
                                     session_id="old-session", role="author", cwd=str(self.root),
                                     model=model, effort=effort)
        return dict(member=worker, prompt="fix", task_id=task, task_kind="code", task_profile=profile,
                    reviewer="deepseek" if member == "codex" else "codex")

    def test_explicit_fresh_uses_current_recipe_without_session_lookup(self):
        for model, effort, profile, expected in (
            ("gpt-5-pro", "max", "development", ("gpt-5", "medium")),
            ("gpt-5", "medium", "architecture", ("gpt-5-pro", "high")),
        ):
            with self.subTest(profile=profile):
                args = self.local_fix(model, effort, profile)
                with patch.object(sessions, "get_task_session", wraps=sessions.get_task_session) as lookup:
                    _, specs, _, meta = dispatch.validate_cli_dispatch(**args, fresh_session=True)
                self.assertEqual((meta["model"], meta["effective_effort"]), expected)
                self.assertNotEqual(meta.get("rework_strategy"), "warm_same_tier")
                self.assertNotIn("_warm_tier", specs["codex_rw"]["cli_cfg"])
                lookup.assert_not_called()

    def test_local_fix_tracks_high_quality_expiry(self):
        args = self.local_fix("gpt-5-pro", "max", "architecture")
        now = datetime.now().astimezone()
        with patch.dict(os.environ, COWORK_QUOTA_FILE=str(self.root / "quota.json")):
            quota.set_member_mode("codex", "high_quality", duration="1h", now=now)
            active = dispatch.validate_cli_dispatch(**args)[-1]
            self.assertEqual((active["rework_strategy"], active["effective_effort"]), ("warm_same_tier", "max"))
            with patch.object(quota, "_now", return_value=now + timedelta(hours=1)):
                expired = dispatch.validate_cli_dispatch(**args)[-1]
            self.assertEqual((expired["rework_strategy"], expired["effective_effort"]), ("rebuild", "high"))

    def test_obsolete_tier_rebuilds_without_relaxing_cwd(self):
        def execute(command, **kwargs):
            Path(command[command.index("-o") + 1]).write_text("OK")
            event = dict(type="thread.started", thread_id="new-session")
            return subprocess.CompletedProcess(command, 0, json.dumps(event), "")

        self.enterContext(patch.object(dispatch, "resolve_bin", return_value="/fake/codex"))
        run = self.enterContext(patch.object(dispatch, "_run_command", side_effect=execute))
        (self.root / ".git").mkdir()
        other = self.root / "other"
        other.mkdir()
        for model, effort in (("gpt-5-pro", "max"), ("retired", "low"), ("gpt-5", "off")):
            with self.subTest(model=model, effort=effort):
                args = self.local_fix(model, effort, "development")
                _, specs, _, meta = dispatch.validate_cli_dispatch(**args, fresh_session=False)
                self.assertEqual((meta["model"], meta["effective_effort"]), ("gpt-5", "medium"))
                self.assertNotIn("_warm_tier", specs["codex_rw"]["cli_cfg"])
                self.assertIn("cwd 不匹配", dispatch.dispatch_cli(**args, cwd=str(other)))
                self.assertEqual(dispatch.dispatch_cli(**args, cwd=str(self.root)), "OK")
                self.assertNotIn("resume", run.call_args.args[0])
                row = sessions.get_task_session(args["task_id"], worker="codex_rw", role="author")
                self.assertEqual((row["session_id"], row["model"], row["effort"]),
                                 ("new-session", "gpt-5", "medium"))
                self.assertEqual(dispatch.dispatch_cli(**args, cwd=str(self.root)), "OK")
                self.assertIn("new-session", run.call_args.args[0])

    def test_deepseek_headless_respects_fresh_session_on_local_fix(self):
        args = self.local_fix("deepseek-reasoner", "high", "development", "deepseek_rw")
        with patch.object(dispatch, "resolve_bin", return_value="/fake/deepseek"), \
                patch.object(dispatch, "_dispatch_deepseek_headless", return_value="OK") as run:
            self.assertEqual(dispatch.dispatch_cli(**args, fresh_session=True), "OK")
            self.assertEqual(run.call_args.kwargs["meta"]["effective_effort"], "low")
            self.assertTrue(run.call_args.kwargs["fresh_session"])

    def test_warm_tiers_and_circuit(self):
        sessions.set_active_main(("antigravity", "test"))
        sid = "11111111-1111-4111-8111-111111111111"

        def execute(command, **kwargs):
            Path(command[command.index("-o") + 1]).write_text("OK")
            return subprocess.CompletedProcess(command, 0, json.dumps(dict(type="thread.started", thread_id=sid)), "")

        self.enterContext(patch.object(dispatch, "resolve_bin", return_value="/fake/codex"))
        run = self.enterContext(patch.object(dispatch, "_run_command", side_effect=execute))
        for kind in ("local_fix", "missing_evidence", "env", "reasoning"):
            args = dict(member="codex_rw", prompt="fix", task_id=kind, task_kind="code",
                        task_profile="development", reviewer="deepseek")
            self.assertEqual(dispatch.dispatch_cli(cwd=str(self.root), **args), "OK")
            aid = budget.ledger_snapshot()["attempts"][-1]["attempt_id"]
            reason = ["--category", "env"] if kind == "env" else ["--rework-type", kind]
            self.invoke(["pm", "reject", "--task-id", kind, "--attempt-id", aid, "--reviewer", "deepseek",
                         "--reason", "缺口", "--json", *reason])
            self.assertEqual(budget.ledger_snapshot()["acceptances"][-1]["rework_type"], kind)
            if kind == "reasoning":
                meta = dispatch.validate_cli_dispatch(**args)[-1]
                self.assertEqual(meta["rework_strategy"], "escalate")
                self.assertEqual(meta["model"], "gpt-5-pro")
                continue
            if kind == "env":
                meta = dispatch.validate_cli_dispatch(**args)[-1]
                self.assertEqual(meta["rework_strategy"], "reroute_same_tier")
                self.assertEqual(meta["rework_reject_count"], 0)
                continue
            args.update(task_profile="architecture", risk="high")
            meta = dispatch.validate_cli_dispatch(**args)[-1]
            self.assertEqual(meta["rework_strategy"], "warm_same_tier")
            self.assertEqual((meta["model"], meta["effective_effort"]), ("gpt-5", "medium"))
            self.assertEqual(dispatch.dispatch_cli(cwd=str(self.root), **args), "OK")
            self.assertIn(sid, run.call_args.args[0])
            self.assertIn("resume", run.call_args.args[0])
            budget.record_acceptance(member="codex", task_kind="code", task_id=kind, outcome="failed",
                                     category="business", rework_type="local_fix", require_match=True)
            if kind != "env":
                for method in (dispatch.validate_cli_dispatch, dispatch.dispatch_cli):
                    with self.assertRaisesRegex(ValueError, "^rework_circuit_open:"):
                        method(**args)
                self.assertTrue(dispatch.validate_cli_dispatch(**args, allow_rework_override=True)[-1]["rework_override"])
        for member in ("codex_rw", "deepseek_rw"):
            with self.assertRaisesRegex(ValueError, "^rework_circuit_open:"):
                dispatch.dispatch_cli(member, "fix", task_kind="code", task_profile="development",
                                      same_hypothesis_failures=2)

    def test_reset_after_pass(self):
        events = [dict(task_id="t", member="codex", source_attempt_id=str(i), outcome=outcome)
                  for i, outcome in enumerate(("failed", "passed", "failed"))]
        with patch.object(budget, "ledger_snapshot", return_value={"acceptances": events}):
            self.assertEqual(dispatch._rework_reject_count("t", "codex"), 1)
            events.append(dict(events[-1], member="deepseek", source_attempt_id="other"))
            self.assertEqual(dispatch._rework_reject_count("t", "codex"), 0)

    def test_readonly_report_keeps_legacy_presets_without_granting_dispatch(self):
        for kind in ("code", "script"):
            for effort in (None, "low", "medium", "high"):
                result = router.recommend_route(member="aws_quick", task_kind=kind, explicit_effort=effort)
                self.assertEqual((result["model"], result["effort"]), ("quick-balanced", effort or "medium"))
            with self.assertRaises(ValueError):
                dispatch.validate_cli_dispatch("aws_quick", "write", task_kind=kind, task_profile="development")

    def test_reviewer_attempts_and_session_boundaries(self):
        sessions.set_active_main(("antigravity", "test"))
        aid = budget.begin_dispatch(member="deepseek_rw", task_kind="code", task_id="change", role="author")
        budget.finish_dispatch(aid)
        calls = []

        def execute(command, **kwargs):
            key = "--resume" if "--resume" in command else "--session-id"
            sid = command[command.index(key) + 1]
            prompt = str(command) + str(kwargs.get("input"))
            calls.append((key, sid, "[复核反偏见规则]" in prompt))
            output = json.dumps(dict(type="result", result="VERDICT: APPROVE", session_id=sid))
            return subprocess.CompletedProcess(command, 0, output, "")

        self.enterContext(patch.object(dispatch, "resolve_bin", return_value="/fake/claude"))
        self.enterContext(patch.object(dispatch, "_run_command", side_effect=execute))
        for scope, risk in ((None, None), ("local_fix", None), ("expanded", None), ("local_fix", "high")):
            reply = dispatch.dispatch_cli(
                "claude", "review", cwd=str(self.root), task_id="change", task_kind="doc_review",
                role="reviewer", reviewed_attempt_id=aid, reviewed_files=[self.story], review_scope=scope,
                risk=risk, allowed_tools=["Read", "Grep", "Glob"], task_profile="doc_review",
            )
            self.assertEqual(reply, "VERDICT: APPROVE")
        self.assertEqual([key for key, _, _ in calls], ["--session-id", "--resume", "--session-id", "--session-id"])
        self.assertEqual([bias for _, _, bias in calls], [False, True, False, False])
        self.assertEqual(calls[0][1], calls[1][1])
        self.assertEqual(len({sid for _, sid, _ in calls}), 3)
        rows = budget.ledger_snapshot(task_id="change")["attempts"]
        self.assertEqual(len({row["attempt_id"] for row in rows}), 5)
        for row in rows[1:]:
            self.assertEqual(row["access"], "read-only")
            self.assertEqual(row["reviewed_attempt_id"], aid)
            self.assertGreater(row["start_seq"], rows[0]["finish_seq"])
            self.assertEqual(row["reviewed_files_sha256"], budget.delivery_digest([self.story]))

    def test_review_policy_background_and_sync(self):
        self.enterContext(patch.object(dispatch, "resolve_bin", return_value="/fake/deepseek"))
        bound = self.enterContext(patch.object(dispatch, "_dispatch_deepseek_headless", return_value="OK"))
        launch = self.enterContext(patch.object(reviews, "_launch_budgeted_job", return_value={"ok": True}))
        for scope, risk, fresh in (("local_fix", None, False), ("expanded", None, True),
                                   ("local_fix", "high", True), (None, "high", True)):
            args = dict(task_kind="doc_review", role="reviewer", task_profile="doc_review",
                        risk=risk, review_scope=scope, task_id="review", fresh_session=False)
            for kind, extra in (("cli", dict(member="deepseek_ro", reviewer="agy_worker", prompt="check")),
                                ("deepseek", dict(author="agy_worker", task="check"))):
                method = dispatch.dispatch_deepseek if kind == "deepseek" else dispatch.dispatch_cli
                self.assertEqual(method(**args, **extra), "OK")
                self.assertIs(bound.call_args.kwargs["fresh_session"], fresh)
                self.assertEqual(bound.call_args.args[2].count("[复核反偏见规则]"), int(not fresh))
                result = reviews.start_job(kind, **args, **extra)
                self.assertTrue(result.get("ok"), result)
                request = launch.call_args.kwargs["request"]
                self.assertIs(request["fresh_session"], fresh)
                self.assertEqual(launch.call_args.kwargs["prompt_text"].startswith("[复核反偏见规则]"), not fresh)
