#!/usr/bin/env python3


import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from tests import pilot_scripts

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = pilot_scripts()
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import decision_pilot
import delivery_eval

SCRIPT_PATH = SCRIPTS_DIR / "delivery_eval.py"


def _write_ledger(path, events):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n"
    path.write_text(text, encoding="utf-8")


def _measured_attempt_events(
    attempt_id,
    task_id,
    *,
    member = "codex",
    model = "gpt-5-pro",
    effort = "high",
    task_kind = "code",
    task_profile = "development",
    role = "author",
    outcome = "ok",
    uncached_input = 1000,
    cached_input = 200,
    output_tokens = 150,
    duration_ms = 1200,
    estimated_output = False,
):
    start_ev = {
        "attempt_id": attempt_id,
        "phase": "start",
        "ts": "2026-12-29T10:00:00+0800",
        "day": "2026-12-29",
        "task_id": task_id,
        "member": member,
        "worker": f"{member}_ro" if role == "reviewer" else f"{member}_rw",
        "model": model,
        "effective_effort": effort,
        "task_kind": task_kind,
        "task_profile": task_profile,
        "role": role,
        "input_tokens": 50,
        "estimated": True,
        "outcome": "running",
    }
    finish_ev = {
        "attempt_id": attempt_id,
        "phase": "finish",
        "ts": "2026-12-29T10:01:00+0800",
        "day": "2026-12-29",
        "outcome": outcome,
        "input_tokens": uncached_input + cached_input,
        "cached_input_tokens": cached_input,
        "uncached_input_tokens": uncached_input,
        "output_tokens": output_tokens,
        "estimated": estimated_output,
    }
    if duration_ms is not None:
        finish_ev["duration_ms"] = duration_ms
    return [start_ev, finish_ev]


def _acceptance_event(
    task_id,
    source_attempt_id,
    *,
    member = "codex",
    task_kind = "code",
    outcome = "passed",
    category = None,
):
    return {
        "attempt_id": f"acc_{task_id}_{source_attempt_id or 'none'}_{outcome}",
        "phase": "acceptance",
        "kind": "acceptance",
        "ts": "2026-12-29T10:02:00+0800",
        "day": "2026-12-29",
        "task_id": task_id,
        "source_attempt_id": source_attempt_id,
        "member": member,
        "task_kind": task_kind,
        "outcome": outcome,
        "category": category,
    }


class TestDeliveryEval(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _load_and_eval(self, events, signals = None):
        ledger_path = self.root / "state" / "usage" / "ledger.jsonl"
        _write_ledger(ledger_path, events)
        old_env = os.environ.pop("COWORK_USAGE_FILE", None)
        try:
            attempts, acceptances, raw_by_attempt = decision_pilot._load_ledger(self.root)
        finally:
            if old_env is not None:
                os.environ["COWORK_USAGE_FILE"] = old_env
        return delivery_eval.evaluate(attempts, acceptances, raw_by_attempt, signals=signals)

    def test_actual_input_survives_missing_output(self):
        from cowork import budget
        from unittest.mock import patch

        ledger = self.root / "state" / "usage" / "ledger.jsonl"
        with patch.dict(os.environ, {"COWORK_USAGE_FILE": str(ledger)}):
            for key, value in (("unknown", None), ("zero", 0), ("one", 1)):
                usage = {"input_tokens": 100, "input_tokens_details": {"cache_read_tokens": 40}}
                if value is not None:
                    usage["output_tokens"] = value
                attempt = budget.begin_dispatch(member="deepseek", task_kind="code", role="author", task_id=key)
                budget.finish_dispatch(attempt, usage=usage, output_chars=80)
            attempt = budget.begin_dispatch(member="deepseek", task_kind="code", role="author", task_id="partial")
            budget.finish_dispatch(attempt, usage={"cache_read_tokens": 40})
            result = delivery_eval.evaluate(*decision_pilot._load_ledger(self.root))
        for key, value in (("unknown", None), ("zero", 0), ("one", 1)):
            task = result["tasks"][key]
            self.assertEqual(task["measured_uncached_input_tokens"], 60)
            self.assertEqual(task["output_tokens"], value)
            self.assertEqual(task["estimated_output_calls"], int(value is None))
        self.assertIsNone(result["tasks"]["partial"]["measured_uncached_input_tokens"])

    def test_empty_and_none_inputs_return_none_rates_and_preserve_preset(self):
        for rep in (
            delivery_eval.evaluate([], [], {}),
            delivery_eval.evaluate([], [], {}, signals={}),
            delivery_eval.evaluate(None, None, None, signals=None),
        ):
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["states"], {})
            self.assertEqual(rep["groups"], [])
            self.assertIn("min_settled_tasks", rep["thresholds"])
            self.assertIn("min_settled_tasks", rep["threshold_reasons"])

            summary = rep["summary"]
            self.assertEqual(summary["total_tasks"], 0)
            self.assertEqual(summary["qualified_tasks"], 0)
            self.assertIsNone(summary["net_input_per_qualified"])
            self.assertIsNone(summary["cost"]["measured_settled_uncached_input_tokens"])

            for rate_key in (
                "delivery_rate",
                "first_pass_rate",
                "self_correction_rate",
                "escape_rate",
                "human_intervention_rate",
                "human_time_rate",
                "business_rework_rate",
            ):
                metric = summary["rates"][rate_key]
                self.assertEqual(metric["numerator"], 0)
                self.assertEqual(metric["denominator"], 0)
                self.assertEqual(metric["unknown"], 0)
                self.assertIsNone(metric["rate"], f"{rate_key} must be None when denominator is 0")

            for opt_cost_key in (
                "cached_input_tokens",
                "output_tokens",
                "duration_ms",
                "pm_input_tokens",
                "pm_output_tokens",
                "quota_pct",
                "api_usd",
            ):
                self.assertIsNone(summary["cost"][opt_cost_key]["total"])
                self.assertEqual(summary["cost"][opt_cost_key]["known_tasks"], 0)
                self.assertEqual(summary["cost"][opt_cost_key]["missing_tasks"], 0)

            rec = delivery_eval.recommend(
                rep, "code", "development", "quality", candidates=["codex"]
            )
            self.assertIsNone(rec["selected"])
            self.assertTrue(rec["fallback_to_preset"])
            self.assertEqual(rec["reason_code"], "no_matching_groups")

    def test_dedup_review_only_stale_pass_rework_and_escaped_states(self):
        events = []
        events.append({
            "attempt_id": "c_hit",
            "phase": "finish",
            "task_id": "t_cached_only",
            "member": "codex",
            "task_kind": "code",
            "outcome": "cache_hit",
            "cached": True,
        })
        events.extend(_measured_attempt_events("u_1", "", member="codex"))

        events.extend(
            _measured_attempt_events(
                "rev_1",
                "t_review_only",
                member="deepseek",
                model="deepseek-reasoner",
                effort="high",
                task_kind="doc_review",
                role="reviewer",
            )
        )
        events.append(
            _acceptance_event("t_review_only", "rev_1", member="deepseek", task_kind="doc_review", outcome="passed")
        )

        events.extend(_measured_attempt_events("a_unverified", "t_orphan_acc", outcome="ok"))
        events.append(_acceptance_event("t_orphan_acc", None, outcome="passed"))

        events.extend(_measured_attempt_events("a_old_ok", "t_reopen_pending", outcome="ok"))
        events.append(_acceptance_event("t_reopen_pending", "a_old_ok", outcome="passed"))
        events.extend(_measured_attempt_events("a_new_undecided", "t_reopen_pending", outcome="ok"))

        events.extend(_measured_attempt_events("a_old_ok2", "t_reopen_error", outcome="ok"))
        events.append(_acceptance_event("t_reopen_error", "a_old_ok2", outcome="passed"))
        events.extend(_measured_attempt_events("a_new_err", "t_reopen_error", outcome="error"))

        events.extend(_measured_attempt_events("a_rw_1", "t_rework_pass", outcome="ok"))
        events.append(_acceptance_event("t_rework_pass", "a_rw_1", outcome="failed", category="business"))
        events.extend(_measured_attempt_events("a_rw_2", "t_rework_pass", outcome="ok"))
        events.append(_acceptance_event("t_rework_pass", "a_rw_2", outcome="passed"))

        events.extend(_measured_attempt_events("a_fp_1", "t_clean_pass", outcome="ok"))
        events.append(_acceptance_event("t_clean_pass", "a_fp_1", outcome="passed"))

        events.extend(_measured_attempt_events("a_esc_1", "t_escaped", outcome="ok"))
        events.append(_acceptance_event("t_escaped", "a_esc_1", outcome="passed"))

        rep = self._load_and_eval(
            events,
            signals={
                "t_escaped": {"escaped": True},
                "t_clean_pass": {"escaped": False},
            },
        )

        self.assertNotIn("t_cached_only", rep["states"])
        self.assertNotIn("t_review_only", rep["states"])
        self.assertEqual(rep["excluded"]["review_only_task_ids"], ["t_review_only"])
        self.assertEqual(rep["excluded"]["cached_calls"], 1)
        self.assertEqual(rep["excluded"]["unscoped_calls"], 1)
        self.assertEqual(rep["excluded"]["reviewer_bound_acceptances"], 1)

        self.assertEqual(
            rep["states"],
            {
                "t_clean_pass": "passed",
                "t_escaped": "escaped",
                "t_orphan_acc": "pending",
                "t_reopen_error": "failed",
                "t_reopen_pending": "pending",
                "t_rework_pass": "passed",
            },
        )

        s = rep["summary"]
        self.assertEqual(s["qualified_tasks"], 2)
        self.assertEqual(s["first_pass_tasks"], 1)
        self.assertEqual(s["first_pass_rate"], {"numerator": 1, "denominator": 2, "unknown": 2, "rate": 0.5})
        self.assertEqual(s["delivery_rate"], {"numerator": 2, "denominator": 4, "unknown": 2, "rate": 0.5})
        self.assertEqual(s["escape_rate"], {"numerator": 1, "denominator": 2, "unknown": 1, "rate": 0.5})

    def test_sunk_cost_amortization_measured_subset_and_missing_fields(self):
        events = []
        events.extend(
            _measured_attempt_events(
                "ok_a", "t_ok", uncached_input=1000, cached_input=400, output_tokens=200, duration_ms=1500
            )
        )
        events.extend(
            _measured_attempt_events(
                "ok_r",
                "t_ok",
                member="deepseek",
                model="deepseek-reasoner",
                effort="high",
                role="reviewer",
                uncached_input=500,
                cached_input=100,
                output_tokens=80,
                duration_ms=600,
            )
        )
        events.append(_acceptance_event("t_ok", "ok_a", outcome="passed"))

        events.extend(
            _measured_attempt_events(
                "fail_a", "t_fail", uncached_input=800, cached_input=100, output_tokens=60, duration_ms=900
            )
        )
        events.append(_acceptance_event("t_fail", "fail_a", outcome="failed", category="env"))

        events.extend(
            _measured_attempt_events(
                "ab_a", "t_abandoned", uncached_input=600, cached_input=0, output_tokens=40, duration_ms=700
            )
        )

        events.extend(
            _measured_attempt_events(
                "esc_a", "t_escaped", uncached_input=700, cached_input=50, output_tokens=90, duration_ms=None
            )
        )
        events.append(_acceptance_event("t_escaped", "esc_a", outcome="passed"))

        events.extend([
            {
                "attempt_id": "inc_a",
                "phase": "start",
                "task_id": "t_inc_pass",
                "member": "codex",
                "model": "gpt-5-pro",
                "effective_effort": "high",
                "task_kind": "code",
                "task_profile": "development",
                "input_tokens": 300,
                "estimated": True,
                "outcome": "running",
            },
            {
                "attempt_id": "inc_a",
                "phase": "finish",
                "outcome": "ok",
                "output_tokens": 45,
                "estimated": True,
                "duration_ms": 500,
            },
            _acceptance_event("t_inc_pass", "inc_a", outcome="passed"),
        ])

        events.extend(
            _measured_attempt_events(
                "pend_a", "t_pending", uncached_input=900, cached_input=100, output_tokens=70, duration_ms=800
            )
        )

        signals = {
            "t_ok": {
                "pm_member": "codex",
                "pm_model": "gpt-5-pro",
                "pm_effort": "high",
                "pm_input": 420,
                "pm_output": 110,
                "quota_pct": 1.5,
                "api_usd": 0.12,
                "quota": "normal",
                "verifiability": "strong",
                "risk": "low",
            },
            "t_abandoned": {
                "abandoned": True,
                "pm_input": True,
                "human_minutes": False,
            },
            "t_escaped": {"escaped": True},
            "t_signal_only_missing_ledger": {"risk": "high"},
        }

        rep = self._load_and_eval(events, signals=signals)
        s = rep["summary"]
        cost = s["cost"]

        self.assertEqual(rep["states"]["t_signal_only_missing_ledger"], "pending")
        self.assertEqual(s["qualified_tasks"], 2)
        self.assertEqual(cost["measured_settled_tasks"], 4)
        self.assertEqual(cost["measured_qualified_tasks"], 1)
        self.assertEqual(cost["measured_settled_uncached_input_tokens"], 3600)
        self.assertEqual(cost["measured_settled_author_uncached_input_tokens"], 3100)
        self.assertEqual(cost["measured_settled_reviewer_uncached_input_tokens"], 500)
        self.assertEqual(cost["measured_sunk_uncached_input_tokens"], 2100)
        self.assertEqual(s["net_input_per_qualified"], 3600.0)

        self.assertEqual(cost["pending_tasks"], 2)
        self.assertEqual(cost["pending_measured_tasks"], 1)
        self.assertEqual(cost["pending_measured_uncached_input_tokens"], 900)

        self.assertEqual(cost["cached_input_tokens"], {"total": 750, "known_tasks": 5, "missing_tasks": 2})
        self.assertEqual(
            cost["output_tokens"],
            {"total": 540, "known_tasks": 5, "missing_tasks": 2, "estimated_calls": 1},
        )
        self.assertEqual(cost["duration_ms"]["known_tasks"], 5)
        self.assertEqual(cost["duration_ms"]["missing_tasks"], 2)
        self.assertEqual(
            cost["estimated_input_tokens"],
            {"total": 300, "tasks_with_estimate": 1, "calls": 0},
        )
        self.assertEqual(
            cost["incomplete_input"],
            {"tasks_with_incomplete": 1, "ledger_missing_tasks": 1, "calls": 1},
        )
        self.assertEqual(cost["pm_input_tokens"], {"total": 420, "known_tasks": 1, "missing_tasks": 6})
        self.assertEqual(cost["pm_output_tokens"], {"total": 110, "known_tasks": 1, "missing_tasks": 6})
        self.assertEqual(cost["quota_pct"], {"total": 1.5, "known_tasks": 1, "missing_tasks": 6})
        self.assertEqual(cost["api_usd"], {"total": 0.12, "known_tasks": 1, "missing_tasks": 6})
        self.assertEqual(s["context"]["pm_observed_tasks"], 1)
        self.assertEqual(s["context"]["pm_unknown_tasks"], 6)

        self.assertEqual(s["rework_breakdown"]["env_rework_tasks"], 1)
        self.assertEqual(s["business_rework_rate"]["numerator"], 0)

    def test_multi_author_and_tier_shift_not_credited_as_independent_group_success(self):
        events = []
        events.extend(
            _measured_attempt_events(
                "d1", "t1", member="deepseek", model="deepseek-reasoner", effort="low", uncached_input=1000
            )
        )
        events.append(_acceptance_event("t1", "d1", member="deepseek", outcome="passed"))

        events.extend(
            _measured_attempt_events(
                "d2_a", "t2", member="deepseek", model="deepseek-reasoner", effort="low", uncached_input=1000
            )
        )
        events.append(_acceptance_event("t2", "d2_a", member="deepseek", outcome="failed", category="business"))
        events.extend(
            _measured_attempt_events(
                "d2_b", "t2", member="codex", model="gpt-5-pro", effort="high", uncached_input=4000
            )
        )
        events.append(_acceptance_event("t2", "d2_b", member="codex", outcome="passed"))

        events.extend(
            _measured_attempt_events(
                "d3_a", "t3", member="deepseek", model="deepseek-reasoner", effort="low", uncached_input=1000
            )
        )
        events.append(_acceptance_event("t3", "d3_a", member="deepseek", outcome="failed", category="business"))
        events.extend(
            _measured_attempt_events(
                "d3_b", "t3", member="deepseek", model="deepseek-reasoner", effort="high", uncached_input=2000
            )
        )
        events.append(_acceptance_event("t3", "d3_b", member="deepseek", outcome="passed"))

        rep = self._load_and_eval(events)
        self.assertEqual(rep["summary"]["qualified_tasks"], 3)
        self.assertEqual(rep["summary"]["independent_qualified_tasks"], 1)
        self.assertEqual(rep["summary"]["assisted_passed_tasks"], 2)
        self.assertEqual(rep["summary"]["rescued_by_other_member_tasks"], 1)
        self.assertEqual(rep["summary"]["tier_shifted_passed_tasks"], 1)

        self.assertEqual(len(rep["groups"]), 1)
        grp = rep["groups"][0]
        self.assertEqual(
            (grp["task_kind"], grp["task_profile"], grp["member"], grp["model"], grp["effective_effort"]),
            ("code", "development", "deepseek", "deepseek-reasoner", "low"),
        )
        self.assertEqual(grp["task_passed_tasks"], 3)
        self.assertEqual(grp["multi_author_tasks"], 1)
        self.assertEqual(grp["tier_changed_tasks"], 2)
        self.assertEqual(grp["qualified_tasks"], 1)
        self.assertEqual(grp["delivery_rate"]["rate"], 0.3333)
        self.assertEqual(grp["net_input_per_qualified"], 9000.0)

        rec = delivery_eval.recommend(
            rep,
            "code",
            "development",
            "economy",
            risk="low",
            verifiability="strong",
            candidates=["deepseek"],
        )
        self.assertIsNone(rec["selected"])
        self.assertIn("low_delivery_rate", rec["observations"][0]["blocked_by"])

    def test_signal_rates_and_escape_denominator_protection(self):
        events = []
        for idx, outcome in enumerate(("passed", "passed", "failed"), start=1):
            tid = f"t_sig_{idx}"
            aid = f"a_sig_{idx}"
            events.extend(_measured_attempt_events(aid, tid))
            events.append(_acceptance_event(tid, aid, outcome=outcome))

        signals = {
            "t_sig_1": {
                "self_correction": True,
                "escaped": False,
                "human": False,
                "human_minutes": 0,
                "quota": "low",
                "risk": "low",
                "verifiability": "strong",
            },
            "t_sig_2": {
                "self_correction": False,
                "human": True,
                "human_minutes": 12.5,
                "quota": "normal",
                "risk": "high",
                "verifiability": "weak",
            },
            "t_sig_3": {
                "escaped": False,
            },
        }
        rep = self._load_and_eval(events, signals=signals)
        rates = rep["summary"]["rates"]
        self.assertEqual(rates["self_correction_rate"], {"numerator": 1, "denominator": 2, "unknown": 1, "rate": 0.5})
        self.assertEqual(rates["escape_rate"], {"numerator": 0, "denominator": 1, "unknown": 1, "rate": 0.0})
        self.assertEqual(rates["human_intervention_rate"], {"numerator": 1, "denominator": 2, "unknown": 1, "rate": 0.5})
        self.assertEqual(rates["human_time_rate"], {"numerator": 12.5, "denominator": 2, "unknown": 1, "rate": 6.25})

        ctx = rep["summary"]["context"]
        self.assertEqual(ctx["by_quota"]["low"]["tasks"], 1)
        self.assertEqual(ctx["by_quota"]["normal"]["tasks"], 1)
        self.assertEqual(ctx["by_quota"]["unknown"]["tasks"], 1)
        self.assertEqual(ctx["by_risk"]["high"]["tasks"], 1)
        self.assertEqual(ctx["by_verifiability"]["strong"]["tasks"], 1)

    def test_recommend_positive_and_negative_gates(self):
        events = []
        signals = {}

        for i in range(4):
            tid, aid = f"codex_ok_{i}", f"ca_{i}"
            events.extend(
                _measured_attempt_events(
                    aid, tid, member="codex", model="gpt-5-pro", effort="high", uncached_input=5000
                )
            )
            events.append(_acceptance_event(tid, aid, member="codex", outcome="passed"))

        for i in range(2):
            tid, aid = f"deepseek_fp_{i}", f"da_{i}"
            events.extend(
                _measured_attempt_events(
                    aid, tid, member="deepseek", model="deepseek-reasoner", effort="high", uncached_input=1000
                )
            )
            events.append(_acceptance_event(tid, aid, member="deepseek", outcome="passed"))
        events.extend(
            _measured_attempt_events(
                "da_rw1", "deepseek_rw", member="deepseek", model="deepseek-reasoner", effort="high", uncached_input=500
            )
        )
        events.append(_acceptance_event("deepseek_rw", "da_rw1", member="deepseek", outcome="failed", category="business"))
        events.extend(
            _measured_attempt_events(
                "da_rw2", "deepseek_rw", member="deepseek", model="deepseek-reasoner", effort="high", uncached_input=1000
            )
        )
        events.append(_acceptance_event("deepseek_rw", "da_rw2", member="deepseek", outcome="passed"))
        events.extend(
            _measured_attempt_events(
                "da_fail", "deepseek_fail", member="deepseek", model="deepseek-reasoner", effort="high", uncached_input=1000
            )
        )
        events.append(_acceptance_event("deepseek_fail", "da_fail", member="deepseek", outcome="failed", category="business"))

        for i in range(2):
            tid, aid = f"xlb_sparse_{i}", f"xa_{i}"
            events.extend(
                _measured_attempt_events(
                    aid, tid, member="gemini_pi", model="gemini-pro", effort="medium", uncached_input=200
                )
            )
            events.append(_acceptance_event(tid, aid, member="gemini_pi", outcome="passed"))

        for i in range(4):
            tid, aid = f"agy_esc_{i}", f"aa_{i}"
            events.extend(
                _measured_attempt_events(
                    aid, tid, member="agy_worker", model="gemini-2.5-pro-high", effort="high", uncached_input=800
                )
            )
            events.append(_acceptance_event(tid, aid, member="agy_worker", outcome="passed"))
        signals["agy_esc_3"] = {"escaped": True}

        for i in range(3):
            tid, aid = f"grok_hum_{i}", f"ga_{i}"
            events.extend(
                _measured_attempt_events(
                    aid, tid, member="grok", model="grok-3", effort="medium", uncached_input=900
                )
            )
            events.append(_acceptance_event(tid, aid, member="grok", outcome="passed"))
        signals["grok_hum_0"] = {"human": True}
        signals["grok_hum_1"] = {"human": True}

        rep = self._load_and_eval(events, signals=signals)
        all_cands = ["codex", "deepseek", "gemini_pi", "agy_worker", "grok"]

        rec_q = delivery_eval.recommend(
            rep, "code", "development", "quality", candidates=all_cands
        )
        self.assertIsNotNone(rec_q["selected"])
        self.assertEqual(rec_q["selected"]["member"], "codex")
        self.assertFalse(rec_q["fallback_to_preset"])
        self.assertIn("漏放 未知", rec_q["reason"])

        rec_e = delivery_eval.recommend(
            rep,
            "code",
            "development",
            "economy",
            risk="low",
            verifiability="strong",
            candidates=all_cands,
        )
        self.assertIsNotNone(rec_e["selected"])
        self.assertEqual(rec_e["selected"]["member"], "deepseek")
        self.assertEqual(rec_e["selected"]["net_input_per_qualified"], 1500.0)

        by_member = {o["member"]: o for o in rec_e["observations"]}
        self.assertIn("sparse_settled_sample", by_member["gemini_pi"]["blocked_by"])
        self.assertIn("escaped_defect_observed", by_member["agy_worker"]["blocked_by"])
        self.assertIn("high_human_intervention", by_member["grok"]["blocked_by"])

        for bad_risk, bad_verif in (("high", "strong"), ("unknown", "strong"), ("low", "weak"), ("low", "unknown")):
            blocked_rec = delivery_eval.recommend(
                rep,
                "code",
                "development",
                "economy",
                risk=bad_risk,
                verifiability=bad_verif,
                candidates=all_cands,
            )
            self.assertIsNone(blocked_rec["selected"])
            self.assertEqual(blocked_rec["reason_code"], "context_gate_blocked")

        for empty_cands in (None, [], ["   "]):
            obs_rec = delivery_eval.recommend(
                rep,
                "code",
                "development",
                "economy",
                risk="low",
                verifiability="strong",
                candidates=empty_cands,
            )
            self.assertIsNone(obs_rec["selected"])
            self.assertTrue(obs_rec["observation_only"])
            self.assertEqual(obs_rec["reason_code"], "candidates_empty")
            self.assertEqual(len(obs_rec["observations"]), 5)

        fallback_rec = delivery_eval.recommend(
            rep,
            "code",
            "development",
            "economy",
            risk="low",
            verifiability="strong",
            candidates=["gemini_pi", "agy_worker", "grok"],
        )
        self.assertIsNone(fallback_rec["selected"])
        self.assertEqual(fallback_rec["reason_code"], "insufficient_evidence_or_quality")

        with self.assertRaises(ValueError):
            delivery_eval.recommend(rep, "code", "development", "fast", candidates=["codex"])
        with self.assertRaises(ValueError):
            delivery_eval.recommend(rep, "code", "development", "quality", risk="medium", candidates=["codex"])
        with self.assertRaises(ValueError):
            delivery_eval.recommend(rep, "code", "development", "quality", verifiability="partial", candidates=["codex"])
        with self.assertRaises(ValueError):
            delivery_eval.recommend(rep, "code", "development", "quality", candidates="codex")

    def test_estimated_ledger_low_first_pass_same_member_tiers_and_immutability(self):
        events = []
        for i in range(4):
            tid, aid = f"est_only_{i}", f"ea_{i}"
            events.extend([
                {
                    "attempt_id": aid,
                    "phase": "start",
                    "task_id": tid,
                    "member": "agy_worker",
                    "model": "gemini-2.5-flash-medium",
                    "effective_effort": "medium",
                    "task_kind": "writing",
                    "task_profile": "copy",
                    "input_tokens": 400,
                    "estimated": True,
                    "outcome": "running",
                },
                {
                    "attempt_id": aid,
                    "phase": "finish",
                    "outcome": "ok",
                    "input_tokens": 400,
                    "estimated": True,
                },
                _acceptance_event(tid, aid, member="agy_worker", task_kind="writing", outcome="passed"),
            ])

        for i in range(4):
            tid = f"churn_{i}"
            if i < 3:
                events.extend(
                    _measured_attempt_events(
                        f"ch_a_{i}",
                        tid,
                        member="deepseek",
                        model="deepseek-reasoner",
                        effort="low",
                        task_kind="writing",
                        task_profile="copy",
                        uncached_input=300,
                    )
                )
                events.append(
                    _acceptance_event(
                        tid, f"ch_a_{i}", member="deepseek", task_kind="writing", outcome="failed", category="business"
                    )
                )
            events.extend(
                _measured_attempt_events(
                    f"ch_b_{i}",
                    tid,
                    member="deepseek",
                    model="deepseek-reasoner",
                    effort="low",
                    task_kind="writing",
                    task_profile="copy",
                    uncached_input=300,
                )
            )
            events.append(
                _acceptance_event(tid, f"ch_b_{i}", member="deepseek", task_kind="writing", outcome="passed")
            )

        for i in range(4):
            tid, aid = f"cx_hi_{i}", f"cxh_{i}"
            events.extend(
                _measured_attempt_events(
                    aid,
                    tid,
                    member="codex",
                    model="gpt-5-pro",
                    effort="xhigh",
                    task_kind="writing",
                    task_profile="copy",
                    uncached_input=6000,
                )
            )
            events.append(_acceptance_event(tid, aid, member="codex", task_kind="writing", outcome="passed"))

        for i in range(2):
            tid, aid = f"cx_lo_fp_{i}", f"cxl_{i}"
            events.extend(
                _measured_attempt_events(
                    aid,
                    tid,
                    member="codex",
                    model="gpt-5",
                    effort="medium",
                    task_kind="writing",
                    task_profile="copy",
                    uncached_input=900,
                )
            )
            events.append(_acceptance_event(tid, aid, member="codex", task_kind="writing", outcome="passed"))
        events.extend(
            _measured_attempt_events(
                "cxl_rw1",
                "cx_lo_rw",
                member="codex",
                model="gpt-5",
                effort="medium",
                task_kind="writing",
                task_profile="copy",
                uncached_input=450,
            )
        )
        events.append(_acceptance_event("cx_lo_rw", "cxl_rw1", member="codex", task_kind="writing", outcome="failed"))
        events.extend(
            _measured_attempt_events(
                "cxl_rw2",
                "cx_lo_rw",
                member="codex",
                model="gpt-5",
                effort="medium",
                task_kind="writing",
                task_profile="copy",
                uncached_input=450,
            )
        )
        events.append(_acceptance_event("cx_lo_rw", "cxl_rw2", member="codex", task_kind="writing", outcome="passed"))
        events.extend(
            _measured_attempt_events(
                "cxl_f",
                "cx_lo_fail",
                member="codex",
                model="gpt-5",
                effort="medium",
                task_kind="writing",
                task_profile="copy",
                uncached_input=900,
            )
        )
        events.append(_acceptance_event("cx_lo_fail", "cxl_f", member="codex", task_kind="writing", outcome="failed"))

        ledger_path = self.root / "state" / "usage" / "ledger.jsonl"
        _write_ledger(ledger_path, events)
        attempts, acceptances, raw_by_attempt = decision_pilot._load_ledger(self.root)
        signals = {"cx_hi_0": {"self_correction": True, "quota": "normal"}}
        snap_before = copy.deepcopy((attempts, acceptances, raw_by_attempt, signals))

        rep = delivery_eval.evaluate(attempts, acceptances, raw_by_attempt, signals=signals)
        rep_before_rec = copy.deepcopy(rep)

        self.assertEqual((attempts, acceptances, raw_by_attempt, signals), snap_before)

        rec_blocked = delivery_eval.recommend(
            rep,
            "writing",
            "copy",
            "economy",
            risk="low",
            verifiability="strong",
            candidates=["agy_worker", "deepseek"],
        )
        self.assertIsNone(rec_blocked["selected"])
        obs_by_m = {o["member"]: o for o in rec_blocked["observations"] if o["in_candidates"]}
        self.assertIn("insufficient_measured_ledger", obs_by_m["agy_worker"]["blocked_by"])
        self.assertIn("low_first_pass_rate", obs_by_m["deepseek"]["blocked_by"])

        rec_no_cand = delivery_eval.recommend(
            rep, "writing", "copy", "quality", candidates=["claude"]
        )
        self.assertIsNone(rec_no_cand["selected"])
        self.assertEqual(rec_no_cand["reason_code"], "no_candidate_groups")

        rec_cx_q = delivery_eval.recommend(rep, "writing", "copy", "quality", candidates=["codex"])
        self.assertEqual(
            (rec_cx_q["selected"]["model"], rec_cx_q["selected"]["effective_effort"]),
            ("gpt-5-pro", "xhigh"),
        )
        rec_cx_e = delivery_eval.recommend(
            rep, "writing", "copy", "economy", risk="low", verifiability="strong", candidates=["codex"]
        )
        self.assertEqual(
            (rec_cx_e["selected"]["model"], rec_cx_e["selected"]["effective_effort"]),
            ("gpt-5", "medium"),
        )
        self.assertEqual(rec_cx_e["selected"]["net_input_per_qualified"], 1200.0)
        self.assertEqual(rep, rep_before_rec)

    def test_outside_repo_execution_and_direct_sibling_import_zero_side_effects(self):
        outside_cwd = Path(tempfile.mkdtemp(dir=str(self.root)))
        isolated_root = Path(tempfile.mkdtemp(dir=str(self.root)))

        env = os.environ.copy()
        env.pop("COWORK_USAGE_FILE", None)
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT_PATH), "--root", str(isolated_root)],
            cwd=str(outside_cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["states"], {})
        self.assertFalse((isolated_root / "state").exists(), "Read-only eval must never create state/")

        import_check = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                (
                    f"import sys; sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
                    "import decision_pilot, delivery_eval; "
                    f"tri = decision_pilot._load_ledger({str(isolated_root)!r}); "
                    "rep = delivery_eval.evaluate(*tri); "
                    "assert rep['summary']['total_tasks'] == 0"
                ),
            ],
            cwd=str(outside_cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(import_check.returncode, 0)

        import_check_path = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                (
                    "import sys\n"
                    "from pathlib import Path\n"
                    f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
                    "import decision_pilot, delivery_eval\n"
                    f"tri = decision_pilot._load_ledger(Path({str(isolated_root)!r}))\n"
                    "rep = delivery_eval.evaluate(*tri)\n"
                    "rec = delivery_eval.recommend(rep, 'code', 'development', 'quality', candidates=None)\n"
                    "assert rep['states'] == {} and rec['selected'] is None\n"
                ),
            ],
            cwd=str(outside_cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(import_check_path.returncode, 0, msg=import_check_path.stderr)
        self.assertFalse((isolated_root / "state").exists())

    def test_active_running_or_unfinished_call_forces_pending_while_old_stopped_allows_pass(self):
        events = []

        events.append({
            "attempt_id": "old_run_a",
            "phase": "start",
            "task_id": "t_old_author_running",
            "member": "codex",
            "model": "gpt-5-pro",
            "effective_effort": "high",
            "task_kind": "code",
            "task_profile": "development",
            "role": "author",
            "input_tokens": 50,
            "estimated": True,
            "outcome": "running",
        })
        events.extend(_measured_attempt_events("new_ok_a", "t_old_author_running", outcome="ok"))
        events.append(_acceptance_event("t_old_author_running", "new_ok_a", outcome="passed"))

        events.extend(_measured_attempt_events("ok_a_rev_run", "t_reviewer_running", outcome="ok"))
        events.append(_acceptance_event("t_reviewer_running", "ok_a_rev_run", outcome="passed"))
        events.append({
            "attempt_id": "rev_run_1",
            "phase": "start",
            "task_id": "t_reviewer_running",
            "member": "deepseek",
            "model": "deepseek-reasoner",
            "effective_effort": "high",
            "task_kind": "code",
            "task_profile": "development",
            "role": "reviewer",
            "input_tokens": 40,
            "estimated": True,
            "outcome": "running",
        })

        events.append({
            "attempt_id": "no_fin_a",
            "phase": "start",
            "task_id": "t_no_finish_call",
            "member": "codex",
            "model": "gpt-5-pro",
            "effective_effort": "high",
            "task_kind": "code",
            "task_profile": "development",
            "role": "author",
            "input_tokens": 40,
            "estimated": True,
            "outcome": "ok",
        })
        events.extend(_measured_attempt_events("ok_after_no_fin", "t_no_finish_call", outcome="ok"))
        events.append(_acceptance_event("t_no_finish_call", "ok_after_no_fin", outcome="passed"))

        events.extend(_measured_attempt_events("stop_only_a", "t_last_stopped", outcome="stopped"))

        events.extend(_measured_attempt_events("old_stop_a", "t_old_stopped_then_passed", outcome="stopped"))
        events.extend(_measured_attempt_events("new_pass_a", "t_old_stopped_then_passed", outcome="ok"))
        events.append(_acceptance_event("t_old_stopped_then_passed", "new_pass_a", outcome="passed"))

        events.extend(_measured_attempt_events("pass_with_stop_rev_a", "t_old_stopped_reviewer_passed", outcome="ok"))
        events.extend(
            _measured_attempt_events(
                "old_stop_rev",
                "t_old_stopped_reviewer_passed",
                member="deepseek",
                model="deepseek-reasoner",
                role="reviewer",
                outcome="stopped",
            )
        )
        events.append(_acceptance_event("t_old_stopped_reviewer_passed", "pass_with_stop_rev_a", outcome="passed"))

        rep = self._load_and_eval(events)
        self.assertEqual(
            rep["states"],
            {
                "t_last_stopped": "pending",
                "t_no_finish_call": "pending",
                "t_old_author_running": "pending",
                "t_old_stopped_reviewer_passed": "passed",
                "t_old_stopped_then_passed": "passed",
                "t_reviewer_running": "pending",
            },
        )
        self.assertTrue(rep["tasks"]["t_old_author_running"]["has_active_call"])
        self.assertTrue(rep["tasks"]["t_reviewer_running"]["has_active_call"])
        self.assertTrue(rep["tasks"]["t_no_finish_call"]["has_active_call"])
        self.assertFalse(rep["tasks"]["t_last_stopped"]["has_active_call"])
        self.assertFalse(rep["tasks"]["t_old_stopped_then_passed"]["has_active_call"])
        self.assertFalse(rep["tasks"]["t_old_stopped_reviewer_passed"]["has_active_call"])

    def test_partial_cost_lower_bound_exact_none_and_mode_gates(self):
        events = []
        for i in range(3):
            tid, aid = f"p3_ok_{i}", f"p3_a_{i}"
            events.extend(
                _measured_attempt_events(
                    aid, tid, member="deepseek", model="deepseek-reasoner", effort="high", uncached_input=100
                )
            )
            events.append(_acceptance_event(tid, aid, member="deepseek", outcome="passed"))

        events.extend(
            _measured_attempt_events(
                "p3_fail_a", "p3_fail", member="deepseek", model="deepseek-reasoner", effort="high", uncached_input=9999
            )
        )
        events.extend([
            {
                "attempt_id": "p3_fail_r",
                "phase": "start",
                "task_id": "p3_fail",
                "member": "codex",
                "model": "gpt-5-pro",
                "effective_effort": "high",
                "task_kind": "code",
                "task_profile": "development",
                "role": "reviewer",
                "input_tokens": 50,
                "estimated": True,
                "outcome": "running",
            },
            {
                "attempt_id": "p3_fail_r",
                "phase": "finish",
                "outcome": "ok",
                "duration_ms": 400,
            },
        ])
        events.append(_acceptance_event("p3_fail", "p3_fail_a", member="deepseek", outcome="failed", category="business"))

        rep = self._load_and_eval(events)
        grp = rep["groups"][0]
        cost = grp["cost"]
        self.assertEqual(cost["measured_settled_tasks"], 3)
        self.assertEqual(cost["measured_qualified_tasks"], 3)
        self.assertEqual(cost["settled_non_measured_tasks"], 1)
        self.assertEqual(cost["measured_settled_uncached_input_tokens"], 300)
        self.assertEqual(cost["net_input_per_qualified"], 100.0)
        self.assertEqual(cost["all_settled_known_measured_uncached_input_tokens"], 10299)
        self.assertEqual(cost["all_settled_net_input_per_qualified_lower_bound"], 3433.0)
        self.assertIsNone(cost["all_settled_net_input_per_qualified_exact"])

        rec_e = delivery_eval.recommend(
            rep,
            "code",
            "development",
            "economy",
            risk="low",
            verifiability="strong",
            candidates=["deepseek"],
        )
        self.assertIsNone(rec_e["selected"])
        self.assertTrue(rec_e["fallback_to_preset"])
        self.assertIn("incomplete_settled_cost_ledger", rec_e["observations"][0]["blocked_by"])

        events_q = []
        for i in range(4):
            tid, aid = f"q4_ok_{i}", f"q4_a_{i}"
            events_q.extend(
                _measured_attempt_events(
                    aid, tid, member="codex", model="gpt-5-pro", effort="high", uncached_input=100
                )
            )
            events_q.append(_acceptance_event(tid, aid, member="codex", outcome="passed"))
        events_q.extend(
            _measured_attempt_events(
                "q4_fail_a", "q4_fail", member="codex", model="gpt-5-pro", effort="high", uncached_input=9999
            )
        )
        events_q.extend([
            {
                "attempt_id": "q4_fail_r",
                "phase": "start",
                "task_id": "q4_fail",
                "member": "deepseek",
                "model": "deepseek-reasoner",
                "effective_effort": "high",
                "task_kind": "code",
                "task_profile": "development",
                "role": "reviewer",
                "input_tokens": 50,
                "estimated": True,
                "outcome": "running",
            },
            {
                "attempt_id": "q4_fail_r",
                "phase": "finish",
                "outcome": "ok",
                "duration_ms": 300,
            },
        ])
        events_q.append(_acceptance_event("q4_fail", "q4_fail_a", member="codex", outcome="failed", category="business"))

        rep_q = self._load_and_eval(
            events_q,
            signals={
                "q4_ok_0": {"escaped": False},
                "q4_ok_1": {"escaped": False},
            },
        )
        rec_e_q = delivery_eval.recommend(
            rep_q,
            "code",
            "development",
            "economy",
            risk="low",
            verifiability="strong",
            candidates=["codex"],
        )
        self.assertIsNone(rec_e_q["selected"])
        self.assertIn("incomplete_settled_cost_ledger", rec_e_q["observations"][0]["blocked_by"])

        rec_q = delivery_eval.recommend(
            rep_q,
            "code",
            "development",
            "quality",
            candidates=["codex"],
        )
        self.assertIsNotNone(rec_q["selected"])
        self.assertEqual(rec_q["selected"]["member"], "codex")
        self.assertEqual(rec_q["selected"]["all_settled_known_measured_uncached_input_tokens"], 10399)
        self.assertEqual(rec_q["selected"]["all_settled_net_input_per_qualified_lower_bound"], 2599.75)
        self.assertIsNone(rec_q["selected"]["all_settled_net_input_per_qualified_exact"])
        self.assertEqual(rec_q["selected"]["escape_known_tasks"], 2)
        self.assertEqual(rec_q["selected"]["escape_unknown_tasks"], 2)
        self.assertIn("完整可比子集", rec_q["reason"])
        self.assertIn("全体准确值未知", rec_q["reason"])
        self.assertIn("2599.75", rec_q["reason"])
        self.assertIn("实测 2 单", rec_q["reason"])

        events_zero = []
        events_zero.extend(_measured_attempt_events("zf_a", "t_zero_denom", uncached_input=500))
        events_zero.append(_acceptance_event("t_zero_denom", "zf_a", outcome="failed"))
        rep_zero = self._load_and_eval(events_zero)
        z_cost = rep_zero["summary"]["cost"]
        self.assertEqual(z_cost["all_settled_known_measured_uncached_input_tokens"], 500)
        self.assertIsNone(z_cost["all_settled_net_input_per_qualified_lower_bound"])
        self.assertIsNone(z_cost["all_settled_net_input_per_qualified_exact"])

        events_exact = []
        for i in range(3):
            tid, aid = f"ex_ok_{i}", f"ex_a_{i}"
            events_exact.extend(_measured_attempt_events(aid, tid, uncached_input=100))
            events_exact.append(_acceptance_event(tid, aid, outcome="passed"))
        events_exact.extend(_measured_attempt_events("ex_fail_a", "ex_fail", uncached_input=900))
        events_exact.append(_acceptance_event("ex_fail", "ex_fail_a", outcome="failed"))
        rep_exact = self._load_and_eval(events_exact)
        ex_cost = rep_exact["summary"]["cost"]
        self.assertEqual(ex_cost["all_settled_known_measured_uncached_input_tokens"], 1200)
        self.assertEqual(ex_cost["all_settled_net_input_per_qualified_lower_bound"], 400.0)
        self.assertEqual(ex_cost["all_settled_net_input_per_qualified_exact"], 400.0)


if __name__ == "__main__":
    unittest.main()
