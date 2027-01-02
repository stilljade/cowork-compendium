from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
for item in (str(ROOT), str(SRC)):
    if item not in sys.path:
        sys.path.insert(0, item)

from cowork import cli, config, contract, dispatch, gate, pm, quota, reviews, taxonomy
from cowork.adapters import deepseek as deepseek_adapter
from tests._helpers import patch_unpaused_team


class TestVerdictConstraint(unittest.TestCase):
    def test_reviewer_gets_verdict_instruction_and_dedups(self):
        prompt = "请复核此文件"
        out = dispatch._append_review_verdict_constraint(prompt, role="reviewer")
        self.assertIn("VERDICT: APPROVE", out)
        self.assertIn("VERDICT: REQUEST_CHANGES", out)
        self.assertEqual(out, prompt + gate.REVIEW_VERDICT_INSTRUCTION)
        self.assertEqual(dispatch._append_review_verdict_constraint(out, role="reviewer"), out)
        self.assertEqual(dispatch._append_review_verdict_constraint(prompt, role="author"), prompt)

    def test_team_and_guide_templates_aligned(self):
        team = config.load_team()
        ro_prefix = team["dispatch_prompts"]["complex_task_prefix"]["read_only_prefix"]
        self.assertIn("VERDICT: APPROVE", ro_prefix)
        self.assertNotIn("无实质缺陷仅回复 APPROVE", ro_prefix)
        guide_text = (config.CONFIG_DIR / "guide.json").read_text(encoding="utf-8")
        self.assertIn("VERDICT: APPROVE", guide_text)
        self.assertNotIn("无缺陷仅回 `APPROVE`", guide_text)
        self.assertIn("claude", team["dispatch_prompts"]["member_prefixes"])
        self.assertIn("sessions claim", team["dispatch_prompts"]["member_prefixes"]["claude"])


class TestStructuredCooldown(unittest.TestCase):
    def test_tool_result_is_error_true_ignored(self):
        stdout = "\n".join([
            json.dumps({
                "type": "tool_result",
                "is_error": True,
                "content": "HTTP 429 Too Many Requests rate limit reached",
            }),
            json.dumps({
                "role": "tool",
                "type": "error",
                "is_error": True,
                "message": "HTTP 429 Too Many Requests",
            }),
        ])
        texts = dispatch._structured_cooldown_texts("claude", stdout, "")
        self.assertEqual(texts, ())

    def test_error_dict_ignores_dirty_fields_and_extracts_nested_error(self):
        stdout = json.dumps({
            "type": "error",
            "content": "HISTORY_HTTP_429_SHOULD_NOT_APPEAR",
            "history": ["rate limit exceeded in old turn"],
            "stdout": "too many requests in stdout",
            "output": "usage limit in output",
            "error": {
                "status": 429,
                "message": "real upstream throttle",
            },
        })
        texts = dispatch._structured_cooldown_texts("deepseek", stdout, "")
        joined = "\n".join(t for t in texts if t)
        self.assertIn("429", joined)
        self.assertIn("real upstream throttle", joined)
        self.assertNotIn("HISTORY_HTTP_429_SHOULD_NOT_APPEAR", joined)
        self.assertNotIn("old turn", joined)
        self.assertNotIn("in stdout", joined)
        self.assertNotIn("in output", joined)

    def test_final_non_dict_reason_does_not_raise(self):
        stdout = "\n".join([
            json.dumps({"type": "final", "reason": "completed"}),
            json.dumps({"type": "final", "reason": "rate_limit_exceeded"}),
        ])
        texts = dispatch._structured_cooldown_texts("deepseek", stdout, "")
        self.assertEqual(texts, ("rate_limit_exceeded",))

    def test_trailing_plain_text_after_json_preserved(self):
        stdout = "\n".join([
            json.dumps({"type": "assistant", "message": "HTTP 429 ignored"}),
            "HTTP 429 Too Many Requests",
        ])
        texts = dispatch._structured_cooldown_texts("codex", stdout, "")
        self.assertEqual(texts, ("HTTP 429 Too Many Requests",))

    def test_grok_is_error_result_extracts_message_and_triggers_quota_detection(self):
        stdout = '{"type":"result","is_error":true,"result":"HTTP 429 Too Many Requests"}'
        texts = dispatch._structured_cooldown_texts("grok", stdout, "")
        joined = "\n".join(t for t in texts if t)
        self.assertIn("HTTP 429 Too Many Requests", joined)
        self.assertIsNotNone(quota.detect_quota_exhaustion(joined))


class TestTransientRateLimitCooldown(unittest.TestCase):
    def test_transient_429_uses_short_cooldown_when_ratio_healthy(self):
        now = datetime(2027, 1, 3, 1, 0, tzinfo=timezone.utc)
        future_reset = (now + timedelta(days=3)).isoformat()
        fake_cache = {
            "codex": {
                "remaining_ratio": 0.65,
                "reset_at": future_reset,
                "windows": [{"remaining_ratio": 0.65, "reset_at": future_reset}],
            }
        }
        with mock.patch("cowork.provider_quota.get_cached_quotas", return_value=fake_cache), \
             mock.patch("cowork.provider_quota.is_entry_exhausted", return_value=False):
            reset_dt = quota.extract_reset_at(
                "HTTP 429 Too Many Requests",
                now=now,
                member="codex",
                default_minutes=15,
                matched_reason="HTTP 429",
            )
        self.assertEqual(reset_dt, now + timedelta(minutes=15))

    def test_exhausted_quota_uses_official_long_reset(self):
        now = datetime(2027, 1, 3, 1, 0, tzinfo=timezone.utc)
        future_reset = now + timedelta(days=2)
        fake_cache = {
            "codex": {
                "remaining_ratio": 0.0,
                "reset_at": future_reset.isoformat(),
                "windows": [{"remaining_ratio": 0.0, "reset_at": future_reset.isoformat()}],
            }
        }
        with mock.patch("cowork.provider_quota.get_cached_quotas", return_value=fake_cache), \
             mock.patch("cowork.provider_quota.is_entry_exhausted", return_value=True):
            reset_dt = quota.extract_reset_at(
                "HTTP 429 Too Many Requests",
                now=now,
                member="codex",
                default_minutes=15,
                matched_reason="HTTP 429",
            )
        self.assertEqual(reset_dt, future_reset)

    def test_rate_limit_exceeded_uses_short_cooldown_and_quota_exhausted_keeps_long_reset(self):
        now = datetime(2027, 1, 3, 1, 0, tzinfo=timezone.utc)
        future_reset = now + timedelta(days=5)
        fake_cache = {
            "codex": {
                "remaining_ratio": 0.65,
                "reset_at": future_reset.isoformat(),
                "windows": [{"remaining_ratio": 0.65, "reset_at": future_reset.isoformat()}],
            }
        }
        with mock.patch("cowork.provider_quota.get_cached_quotas", return_value=fake_cache), \
             mock.patch("cowork.provider_quota.is_entry_exhausted", return_value=False):
            short_dt = quota.extract_reset_at(
                "rate_limit_exceeded",
                now=now,
                member="codex",
                default_minutes=15,
                matched_reason="rate_limit_exceeded",
            )
            long_dt = quota.extract_reset_at(
                "HTTP 429 Too Many Requests: quota exhausted for this billing period",
                now=now,
                member="codex",
                default_minutes=15,
                matched_reason="HTTP 429",
            )
        self.assertEqual(short_dt, now + timedelta(minutes=15))
        self.assertEqual(long_dt, future_reset)


class TestReviewsWaitAndFallback(unittest.TestCase):
    def test_read_falls_back_to_disk_on_sqlite_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            jobs_dir = state_dir / "jobs"
            jobs_dir.mkdir(parents=True)
            job_id = "job-disk-1"
            (jobs_dir / f"{job_id}.md").write_text("VERDICT: APPROVE\nok", encoding="utf-8")
            (jobs_dir / f"{job_id}.json").write_text(
                json.dumps({"job_id": job_id, "status": "completed", "attempt_id": "att-1"}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"COWORK_STATE_DIR": str(state_dir)}), \
                 mock.patch.object(reviews, "database", side_effect=sqlite3.OperationalError("readonly")):
                result = reviews.read_job(job_id)
            self.assertEqual(result["status"], "completed")
            self.assertIn("VERDICT: APPROVE", result["result"])
            self.assertEqual(result["attempt_id"], "att-1")

    def test_wait_job_polls_until_terminal(self):
        states = iter([
            {"status": "running"},
            {"status": "completed", "result": "VERDICT: APPROVE"},
        ])
        with mock.patch.object(reviews, "read_job", side_effect=lambda *a, **k: next(states)):
            result = reviews.wait_job("job-1", poll_interval=0.05)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"], "VERDICT: APPROVE")


class TestWebEvidenceAndVisualPass(unittest.TestCase):
    def test_visual_pass_required_and_web_evidence_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frozen = root / "author.log"
            frozen.write_text("frozen prompt", encoding="utf-8")
            ev = root / "review.md"
            ev.write_text("VERDICT: APPROVE\nno visual tag\n", encoding="utf-8")
            receipt = root / "receipt.json"
            receipt_data = {
                "task_id": root.name,
                "frozen_file": str(frozen),
                "frozen_sha256": hashlib.sha256(frozen.read_bytes()).hexdigest(),
                "evidence_file": str(ev),
                "channel": "chatgpt_web",
                "author_family": "gpt",
            }
            receipt.write_text(json.dumps(receipt_data), encoding="utf-8")
            with self.assertRaises(gate.GateInputError):
                gate.check_review(
                    task_kind="image",
                    author_family="gpt",
                    reviewer_family="deepseek",
                    web_evidence=receipt,
                    expected_task_id=root.name,
                    expected_frozen_file=frozen,
                )
            ev.write_text("VERDICT: APPROVE\nVISUAL-PASS\n", encoding="utf-8")
            self.assertTrue(
                gate.check_review(
                    task_kind="image",
                    author_family="gpt",
                    reviewer_family="deepseek",
                    web_evidence=receipt,
                    expected_task_id=root.name,
                    expected_frozen_file=frozen,
                )["ok"]
            )
            with self.assertRaises(ValueError):
                gate.check_dispatch(
                    task_kind="image",
                    channel="chatgpt_web",
                    web_evidence=root / "missing.json",
                )

    def test_get_web_channels_dynamic(self):
        channels = gate.get_web_channels()
        self.assertIn("chatgpt_web", channels)
        self.assertIn("google_flow", channels)


class TestDeepSeekAndWebModalities(unittest.TestCase):
    def test_dsml_fragment_rejected(self):
        raw = json.dumps({
            "type": "final",
            "reason": {"kind": "completed"},
            "text": "结果 </｜DSML｜invoke>",
        })
        ok, text = deepseek_adapter.extract_deepseek_final_text(raw, 0)
        self.assertFalse(ok)
        self.assertIn("DSML", text)

    def test_normalize_deepseek_rw_file_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git_bin = shutil.which("git")
            self.assertIsNotNone(git_bin)
            subprocess.run([git_bin, "init", "-q", str(root)], check=True)
            normal = root / "out.txt"
            normal.write_text("hello", encoding="utf-8")
            os.chmod(normal, 0o600)
            old_file = root / "old.txt"
            old_file.write_text("old", encoding="utf-8")
            os.chmod(old_file, 0o600)
            old_ts = time.time() - 120
            os.utime(old_file, (old_ts, old_ts))
            env_file = root / ".env.local"
            env_file.write_text("SECRET=1", encoding="utf-8")
            os.chmod(env_file, 0o600)
            pem_file = root / "cert.pem"
            pem_file.write_text("KEY", encoding="utf-8")
            os.chmod(pem_file, 0o600)
            rsa_file = root / "id_rsa"
            rsa_file.write_text("PRIVATE", encoding="utf-8")
            os.chmod(rsa_file, 0o600)
            token_file = root / "token.json"
            token_file.write_text("{}", encoding="utf-8")
            os.chmod(token_file, 0o600)
            secret_file = root / "my_secret.txt"
            secret_file.write_text("x", encoding="utf-8")
            os.chmod(secret_file, 0o600)
            state_dir = root / "state"
            state_dir.mkdir()
            state_file = state_dir / "s.json"
            state_file.write_text("{}", encoding="utf-8")
            os.chmod(state_file, 0o600)

            started_at = time.time() - 5
            dispatch._normalize_deepseek_rw_file_modes(str(root), started_at=started_at)
            self.assertEqual(os.stat(normal).st_mode & 0o777, 0o644)
            self.assertEqual(os.stat(old_file).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(env_file).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(pem_file).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(rsa_file).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(token_file).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(secret_file).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(state_file).st_mode & 0o777, 0o600)

    def test_resolve_web_config_rejects_cross_modality_model(self):
        team = config.load_team()
        cap = SimpleNamespace(supported_task_kinds=frozenset({"image"}))
        with mock.patch.object(config, "get_model_capability", return_value=cap):
            with self.assertRaisesRegex(ValueError, "does not support task_kind"):
                config.resolve_web_config("google_flow", task_kind="video", team=team)


class TestPmReviewerHandoffAndReview(unittest.TestCase):
    def setUp(self):
        patch_unpaused_team(self, pm="codex")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enterContext(mock.patch.dict(os.environ, COWORK_ACTIVE_PM="codex"))
        self.enterContext(mock.patch.object(pm, "ROOT", self.root))
        self.enterContext(mock.patch.object(gate, "ROOT", self.root))

    def test_reviewer_unavailable_handoff_keeps_author(self):
        team = config.load_team()
        args = SimpleNamespace(
            task_id="t-rev-handoff",
            task_kind="code",
            task_profile="development",
            goal="goal",
            scope="scope",
            deliverable="file.py",
            verify="tests pass",
            stop="stop",
            author="agy_worker",
            reviewer="deepseek",
            mode="auto",
            risk="low",
            verifiability="high",
            cwd=str(self.root),
            delegate=True,
            crisis=False,
            counterexamples=None,
            min_council_seats=None,
        )
        folder = contract.create(
            self.root, args, {"pm": "codex", "author": "agy_worker", "reviewer": "deepseek"},
            str(self.root), pm.auto_route.render_route, route=None,
        )
        card = contract.read(folder, team)
        self.assertIsNotNone(card)
        snap = {"attempts": [], "acceptances": []}
        handoff_args = SimpleNamespace(
            task_id="t-rev-handoff",
            author=None,
            reviewer="codex",
            reason="reviewer paused",
        )
        fake_avail = {"deepseek": {"state": "cooldown"}, "codex": {"state": "available"}}
        with mock.patch.object(quota, "member_availability", return_value=fake_avail), \
             mock.patch.object(pm.budget, "_ledger_lock"), \
             mock.patch.object(pm.budget, "ledger_snapshot", return_value=snap), \
             mock.patch.object(pm.budget, "_filter_snapshot_by_task", return_value=snap):
            result = pm._handoff(handoff_args, snap)
        self.assertTrue(result["ok"])
        self.assertEqual(result["author"], "agy_worker")
        self.assertEqual(result["reviewer"], "codex")
        self.assertEqual(result["handoff_history"][-1]["strategy"], "reviewer_unavailable_handoff")

    def test_pm_review_cli_returns_ok_true(self):
        args = SimpleNamespace(
            task_id="t-rev-ok",
            task_kind="code",
            task_profile="development",
            goal="goal",
            scope="scope",
            deliverable="file.py",
            verify="tests pass",
            stop="stop",
            author="agy_worker",
            reviewer="deepseek",
            mode="auto",
            risk="low",
            verifiability="high",
            cwd=str(self.root),
            delegate=True,
            crisis=False,
            counterexamples=None,
            min_council_seats=None,
        )
        contract.create(
            self.root, args, {"pm": "codex", "author": "agy_worker", "reviewer": "deepseek"},
            str(self.root), pm.auto_route.render_route, route=None,
        )
        snap = {
            "attempts": [{
                "task_id": "t-rev-ok",
                "member": "agy_worker",
                "attempt_id": "att-author-1",
                "outcome": "ok",
                "cached": False,
                "role": "author",
                "task_kind": "code",
            }],
            "acceptances": [],
        }
        job_res = {
            "job_id": "job-123",
            "attempt_id": "att-rev-1",
            "output_file": str(self.root / "out.md"),
            "meta_file": str(self.root / "meta.json"),
        }
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with mock.patch.object(pm.budget, "ledger_snapshot", return_value=snap), \
             mock.patch.object(reviews, "start_job", return_value=job_res), \
             redirect_stdout(buf):
            code = cli.main(["pm", "review", "--task-id", "t-rev-ok", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["task_id"], "t-rev-ok")
        self.assertEqual(payload["channel"], "deepseek_ro")
        self.assertEqual(payload["reviewed_attempt_id"], "att-author-1")
        self.assertEqual(payload["job_id"], "job-123")
        self.assertEqual(payload["attempt_id"], "att-rev-1")

    def test_pm_review_raises_on_start_job_error(self):
        args = SimpleNamespace(
            task_id="t-rev-err",
            task_kind="code",
            task_profile="development",
            goal="goal",
            scope="scope",
            deliverable="file.py",
            verify="tests pass",
            stop="stop",
            author="agy_worker",
            reviewer="deepseek",
            mode="auto",
            risk="low",
            verifiability="high",
            cwd=str(self.root),
            delegate=True,
            crisis=False,
            counterexamples=None,
            min_council_seats=None,
        )
        contract.create(
            self.root, args, {"pm": "codex", "author": "agy_worker", "reviewer": "deepseek"},
            str(self.root), pm.auto_route.render_route, route=None,
        )
        snap = {
            "attempts": [{
                "task_id": "t-rev-err",
                "member": "agy_worker",
                "attempt_id": "att-author-1",
                "outcome": "ok",
                "cached": False,
                "role": "author",
                "task_kind": "code",
            }],
            "acceptances": [],
        }
        review_args = SimpleNamespace(
            task_id="t-rev-err",
            attempt_id=None,
            files=[],
            prompt=None,
            include_diff=False,
            fresh_session=False,
            dry_run=False,
        )
        with mock.patch.object(pm.budget, "ledger_snapshot", return_value=snap), \
             mock.patch.object(reviews, "start_job", return_value={"error": "boom"}):
            with self.assertRaisesRegex(ValueError, "boom"):
                pm.review_task(review_args)

    def test_pm_start_propagates_select_route_value_error(self):
        args = SimpleNamespace(
            task_id="t-route-err",
            task_kind="code",
            task_profile="development",
            goal="goal",
            scope="scope",
            deliverable="file.py",
            verify="tests pass",
            stop="stop",
            author="agy_worker",
            reviewer="deepseek",
            mode="auto",
            risk="low",
            verifiability="high",
            cwd=str(self.root),
            delegate=True,
            crisis=False,
            counterexamples=None,
            min_council_seats=None,
        )
        with mock.patch.object(pm.auto_route, "select_route", side_effect=ValueError("route failed")):
            with self.assertRaisesRegex(ValueError, "route failed"):
                pm.start(args)
        self.assertFalse((self.root / "tasks" / "t-route-err").exists())


if __name__ == "__main__":
    unittest.main()
