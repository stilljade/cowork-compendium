import asyncio
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cowork import auto_route, budget, cli, config, contract, dashboard, dispatch, gate, pm, quota, routing_engine, sessions


class DynamicRoutingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.enterContext(patch.dict(os.environ, {
            "COWORK_USAGE_FILE": str(self.root / "ledger"),
            "COWORK_QUOTA_FILE": str(self.root / "quota"),
            "COWORK_EXECUTION_MODE_FILE": str(self.root / "mode"),
            "COWORK_PROVIDER_QUOTA_CACHE": str(self.root / "provider"),
            "COWORK_SESSIONS_FILE": str(self.root / "sessions"),
            "COWORK_TASK_SESSIONS_FILE": str(self.root / "tasksessions"),
        }))
        os.environ.pop("COWORK_ACTIVE_PM", None)
        self.enterContext(patch.object(pm, "ROOT", self.root))
        self.enterContext(patch.object(quota, "active_avoid_window", return_value=None))
        sessions.set_active_main(("antigravity", "roi-test"))
        self.team = config.load_team()
        self.now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.states = {m: dict(available=True) for m in self.team["members"]}
        self.snap = dict(attempts=[], acceptances=[])

    def sample(self, name, member="codex", outcome="failed", rework="reasoning", task=None, days=0, **kwargs):
        ts = (self.now - timedelta(days=days)).isoformat()
        common = dict(task_id=task or name, member=member, ts=ts)
        self.snap["attempts"].append(dict(common, attempt_id=name, task_kind="code", task_profile="development",
                                          outcome="ok", **kwargs))
        self.snap["acceptances"].append(dict(common, source_attempt_id=name, outcome=outcome,
                                             rework_type=rework, reviewer="grok"))

    def rank(self, profile="development", **kwargs):
        return routing_engine.rank_pairs(self.team, self.snap, "code", profile, "economy", now=self.now,
                                         windows={}, states=self.states, pm="antigravity", **kwargs)

    def invoke(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            status = cli.main([*args, "--json"])
        self.assertEqual(status, code, out.getvalue())
        return json.loads(out.getvalue())

    def test_ledger_posterior_first_pass_and_cost(self):
        self.sample("a", uncached_input_tokens=2000, cached_input_tokens=8000, input_tokens=10000, duration_ms=500)
        self.sample("b", task="a", outcome="passed")
        self.sample("c", outcome="passed")
        self.sample("d", rework="env")
        self.sample("e", role="reviewer")
        self.sample("f", days=31)
        self.sample("g", cached=True)
        self.assertEqual(self.rank()["reviewers"]["grok"]["defect_bonus"], 0)
        self.snap["attempts"].append(dict(task_id="a", member="grok", attempt_id="review", role="reviewer",
                                          outcome="ok", ts=self.now.isoformat(), reviewed_attempt_id="a"))
        score = self.rank()["authors"]["codex"]
        self.assertEqual(score["sample_size"], 2)
        self.assertEqual(score["empirical_rate"], .5)
        self.assertEqual(score["baseline_pass_rate"], .5)
        p = (5 * .5 + 1) / 7
        self.assertAlmostEqual(score["smoothed_pass_rate"], p)
        self.assertAlmostEqual(score["rework_multiplier"], 1 + 1.44 * (1 - p))
        self.assertAlmostEqual(score["expected_e2e_cost"], score["unit_cost"] * score["rework_multiplier"])
        self.assertEqual((score["avg_net_input"], score["cache_rate"], score["avg_duration_ms"]), (2000, .8, 500))
        self.assertGreater(self.rank()["reviewers"]["grok"]["defect_bonus"], 0)

    def test_team_baseline_centers_cold_start_without_reversing_quality(self):
        for i in range(100):
            self.sample(f"agy-{i}", member="agy_worker", outcome="passed" if i < 50 else "failed")
        for i in range(25):
            self.sample(f"codex-{i}", outcome="passed" if i < 15 else "failed")
        baseline = 65 / 125
        for profile in ("architecture", "development"):
            scores = routing_engine.rank_pairs(self.team, self.snap, "code", profile, "quality", now=self.now,
                                                states=self.states, windows={}, pm="antigravity")
            self.assertAlmostEqual(scores["baseline_pass_rate"], baseline)
            cold = scores["authors"]["grok"]
            self.assertEqual(cold["sample_size"], 0)
            self.assertEqual(cold["quality_score"], cold["prior"])
            self.assertAlmostEqual(cold["smoothed_pass_rate"], baseline)
            self.assertAlmostEqual(cold["rework_multiplier"], 1 + 1.44 * (1 - baseline))
            warm = scores["authors"]["codex"]
            p = (5 * baseline + 15) / 30
            self.assertAlmostEqual(warm["smoothed_pass_rate"], p)
            self.assertAlmostEqual(warm["quality_score"], min(100, warm["prior"] + 25 * (p - baseline)))
            self.assertGreater(warm["quality_score"], cold["quality_score"])
            self.assertLess(warm["rework_multiplier"], cold["rework_multiplier"])
            self.assertEqual(scores["recommended"]["author"], "codex")
            below = scores["authors"]["agy_worker"]
            self.assertLess(below["quality_score"], below["prior"])
            self.assertEqual(scores["reviewers"]["codex"]["quality_score"],
                             self.team["members"]["codex"]["capabilities"]["prior_scores"]["review"])

    def test_baseline_bounds_and_empty_window(self):
        self.assertEqual(self.rank()["baseline_pass_rate"], .65)
        self.sample("failed")
        self.assertEqual(self.rank()["baseline_pass_rate"], .45)
        self.snap = dict(attempts=[], acceptances=[])
        self.sample("passed", outcome="passed")
        self.assertEqual(self.rank()["baseline_pass_rate"], .85)

    def test_economy_separates_scripts_from_research(self):
        def explain(kind):
            return self.invoke("route", "--explain", "--task-kind", kind, "--task-profile", kind,
                               "--risk", "low", "--mode", "economy")

        script = explain("script")
        self.assertEqual(script["author"], "codebuddy")
        writers = script["score_breakdown"]["authors"]
        self.assertEqual(writers["codebuddy"]["cost_class"], "free")
        self.assertEqual(writers["codebuddy"]["roi_score"], max(r["roi_score"] for r in writers.values()))
        research = explain("research")
        self.assertIn(research["author"], ("aws_quick", "gemini_pi"))
        specialist = research["score_breakdown"]["authors"][research["author"]]
        priors = self.team["members"][research["author"]]["capabilities"]["prior_scores"]
        self.assertEqual(specialist["prior"], priors["research"])
        self.assertGreater(specialist["prior"], priors["default"])

    def test_rework_outweighs_free(self):
        for i in range(20):
            self.sample(str(i), member="codebuddy")
            self.sample("s" + str(i), outcome="passed")
        scores = self.rank("simple_fix")["authors"]
        self.assertLess(scores["codebuddy"]["unit_cost"], scores["codex"]["unit_cost"])
        self.assertGreater(scores["codebuddy"]["rework_multiplier"], scores["codex"]["rework_multiplier"])
        self.assertLess(scores["codebuddy"]["roi_score"], scores["codex"]["roi_score"])
        self.assertLess(scores["codebuddy"]["score"], scores["codex"]["score"])

    def test_rework_reverses_measured_cost_advantage(self):
        for i in range(20):
            self.sample(f"slow-{i}", member="codebuddy", uncached_input_tokens=80000, duration_ms=240000)
            self.sample(f"fast-{i}", outcome="passed", uncached_input_tokens=1000, duration_ms=5000)
        scores = self.rank("simple_fix")["authors"]
        self.assertLess(scores["codebuddy"]["unit_cost"], scores["codex"]["unit_cost"])
        self.assertGreater(scores["codebuddy"]["expected_e2e_cost"], scores["codex"]["expected_e2e_cost"])
        self.assertLess(scores["codebuddy"]["roi_score"], scores["codex"]["roi_score"])

    def test_tiers_and_protected_slots(self):
        self.assertNotIn("codebuddy", self.rank()["authors"])
        self.assertNotIn("aws_quick", self.rank()["authors"])
        for profile in quota.REVIEW_AND_CRITICAL_PROFILES:
            route = auto_route.select_route("code", profile, "economy")
            self.assertEqual(route["mode"], "quality")
            scores = route["score_breakdown"]
            for table in ("authors", "reviewers"):
                for row in scores[table].values():
                    self.assertEqual((row["weights"]["roi"], row["weights"]["quota"]), (0, 0))
            if profile in quota.TOP_PROFILES:
                self.assertNotIn("deepseek", scores["authors"])
        self.assertGreater(self.rank()["reviewers"]["codex"]["probe_bonus"], 0)
        self.assertEqual(self.rank()["reviewers"]["aws_quick"]["probe_bonus"], 0)

    def test_joint_pairing_explain_and_health(self):
        result = self.invoke("route", "--explain", "--task-kind", "code", "--task-profile", "development")
        scores = result["score_breakdown"]
        values = [a["score"] + r["score"] for m, a in scores["authors"].items()
                  for n, r in scores["reviewers"].items()
                  if self.team["members"][m]["family"] != self.team["members"][n]["family"]]
        self.assertEqual(len(scores["pairs"]), len(values))
        self.assertAlmostEqual(scores["recommended"]["score"], max(values))
        self.assertTrue(scores["eliminated"])
        self.assertEqual(self.rank(reviewer="deepseek")["recommended"]["reviewer"], "deepseek")
        self.states["grok"].update(state="low_quota", avoid_recommended=True,
                                   health_circuit=dict(consecutive_failures=2))
        self.assertEqual(self.rank()["authors"]["grok"]["health_penalty"], -65)
        self.assertEqual(self.rank(), self.rank())

    def test_shared_windows_grace_and_floor(self):
        def metrics(name, source, *ratios):
            windows = {source: [dict(remaining_ratio=r, reset_at=(self.now + timedelta(minutes=t)).isoformat())
                                for r, t in ratios]}
            return routing_engine.quota_metrics(name, self.team["members"][name], windows, self.now)

        self.assertEqual(metrics("agy_worker", "antigravity", (.35, 20))["reset_bonus"], 15)
        self.assertFalse(metrics("chatgpt_web", "codex", (.1, 25))["low_water"])
        self.assertTrue(metrics("codex", "codex", (.24, 300))["low_water"])
        tight = metrics("codex", "codex", (.8, 30), (.04, 5))
        self.assertEqual((tight["quota_score"], tight["reset_bonus"]), (0, 0))
        prior = metrics("codebuddy", "codex", (.99, 10))
        self.assertEqual((prior["quota_source"], prior["remaining_ratio"]), ("unprobed_prior", None))

    def test_rework_strategies(self):
        for kind in ("local_fix", "missing_evidence", "env", "reasoning"):
            self.sample(kind, rework=kind, model="gpt-5", effective_effort="medium")
            plan = routing_engine.plan_rework(kind, self.snap, self.team)
            if kind == "env":
                self.assertEqual((plan["strategy"], plan["business_failures"]), ("reroute_same_tier", 0))
                self.assertNotIn(plan["suggested_author"], (None, "codex", "claude"))
            elif kind == "reasoning":
                self.assertEqual(plan["strategy"], "escalate_tier")
                self.assertNotEqual((plan["next_model"], plan["next_effort"]), ("gpt-5", "medium"))
            else:
                self.assertEqual(plan["strategy"], "warm_same_tier")
        self.sample("again", task="reasoning")
        plan = routing_engine.plan_rework("reasoning", self.snap, self.team)
        self.assertEqual(plan["strategy"], "handoff_cross_family")
        self.assertTrue(plan["score_breakdown"]["recommended"])
        self.sample("top", model="gpt-5-pro", effective_effort="max")
        self.assertEqual(routing_engine.plan_rework("top", self.snap, self.team)["strategy"], "handoff_cross_family")

    def card(self):
        route = auto_route.select_route("code", "development", reviewer="deepseek", root=self.root, author="codex")
        route.pop("score_breakdown")
        route["reason_code"] = "preset"
        data = dict(version=1, task_id="sample", task_kind="code", route=route, cwd=str(self.root),
                    goal="fix", outputs="code", scope="local", stop_conditions="error",
                    roles={k: route[k] for k in contract._ROLES}, review=contract._REVIEW,
                    checks=contract._checks("code", "test"))
        folder = self.root / "tasks" / "sample"
        folder.mkdir(parents=True)
        (folder / "contract.json").write_text(json.dumps(dict(data, sha256=contract._digest(data))))
        (folder / "brief.md").write_text(contract.render_brief(data, auto_route.render_route))
        self.assertEqual(contract.read(folder), data)
        return folder

    def reject(self, kind):
        aid = budget.begin_dispatch(member="codex", worker="codex_rw", task_kind="code", task_id="sample",
                                    role="author", model="gpt-5", effective_effort="medium",
                                    task_profile="development")
        budget.finish_dispatch(aid, outcome="ok")
        return self.invoke("pm", "reject", "--task-id", "sample", "--attempt-id", aid, "--reason", "fix",
                           "--rework-type", kind)["rework_plan"]

    def test_handoff_requires_matching_failed_acceptance(self):
        self.sample("source", outcome="passed")
        transition = dict(source_attempt_id="source", rework_type="reasoning", strategy="handoff_cross_family",
                          from_roles=dict(author="codex"), to_roles=dict(author="grok", reviewer="deepseek"))
        card = dict(handoff_history=[transition])
        route = dict(author="grok", task_kind="code", task_profile="development")
        passed = self.snap["acceptances"][0]
        failed = dict(passed, outcome="failed")
        for events in ([], [passed], [dict(failed, member="grok")], [dict(failed, task_id="other")],
                       [dict(failed, source_attempt_id="other")]):
            with self.subTest(events=events):
                snapshot = dict(self.snap, acceptances=events)
                self.assertIsNone(routing_engine.plan_rework("source", snapshot, self.team, force_circuit=True))
                with self.assertRaisesRegex(ValueError, "交接记录"):
                    auto_route._check_author_history("source", card, route, snapshot)
        for event in (dict(failed, category="env"), dict(failed, rework_type="local_fix")):
            with self.assertRaisesRegex(ValueError, "交接记录"):
                auto_route._check_author_history("source", card, route, dict(self.snap, acceptances=[event]))
        snapshot = dict(self.snap, acceptances=[dict(failed, rework_type=None)])
        self.assertEqual(auto_route._check_author_history("source", card, route, snapshot), [])
        with patch.dict(transition["to_roles"], reviewer="codebuddy"), self.assertRaisesRegex(ValueError, "can_review"):
            auto_route._check_author_history("source", card, route, snapshot)
        with self.assertRaisesRegex(ValueError, "交接记录"):
            auto_route._check_author_history("source", card, route, dict(self.snap, acceptances=[passed, failed]))

    def test_dispatch_enforces_both_capability_floors(self):
        for member, profile, kind in (("codebuddy_rw", "architecture", "code"),
                                      ("codebuddy_rw", "development", "code"),
                                      ("deepseek_rw", "architecture", "code"),
                                      ("gemini_pi", "architecture", "code"),
                                      ("codebuddy_rw", "development", None)):
            with self.subTest(member=member, profile=profile, kind=kind), self.assertRaisesRegex(ValueError, "max_tier"):
                dispatch.validate_cli_dispatch(member, "test", task_kind=kind, task_profile=profile,
                                               reviewer="codex", role="author", task_id="blocked")
        for profile in (None, "local", "simple_fix"):
            with self.subTest(profile=profile):
                with self.assertRaisesRegex(ValueError, "max_tier|can_review"):
                    dispatch.validate_cli_dispatch("codex_rw", "test", task_kind="code", task_profile=profile,
                                                   reviewer="codebuddy_ro", role="author")
                with self.assertRaisesRegex(ValueError, "max_tier|can_review"):
                    dispatch.validate_cli_dispatch("codebuddy_ro", "test", task_kind="doc_review",
                                                   task_profile=profile, role="reviewer")
        with self.assertRaisesRegex(ValueError, "task_profile"):
            dispatch.validate_cli_dispatch("deepseek_ro", "test", role="reviewer", task_profile="unknown")
        dispatch.validate_cli_dispatch("deepseek_ro", "test", task_kind="code", task_profile="architecture", role="reviewer")

    def test_deepseek_checks_author_and_reviewed_member(self):
        with self.assertRaisesRegex(ValueError, "max_tier A < S"):
            dispatch.validate_deepseek_dispatch("probe", task_kind="research", task_profile="architecture", role="author")
        with self.assertRaisesRegex(ValueError, "max_tier B < A"):
            dispatch.validate_deepseek_dispatch("probe", task_kind="code", task_profile="development", author="codebuddy")
        dispatch.validate_deepseek_dispatch("probe", task_kind="code", task_profile="architecture", author="codex")

    def test_default_profile_gates_only_known_kinds(self):
        self.assertTrue(gate.check_role("codebuddy", "grok")["ok"])
        with self.assertRaisesRegex(ValueError, "max_tier B < A"):
            gate.check_role("codebuddy", "grok", task_kind="code")
        self.assertTrue(gate.check_role("codebuddy", "grok", task_kind="script")["ok"])
        self.assertTrue(gate.check_role("deepseek", "codex", task_kind="research")["ok"])
        self.assertTrue(gate.check_role("codebuddy", "grok", task_kind="code", task_profile="simple_fix")["ok"])
        with self.assertRaisesRegex(ValueError, "max_tier B < A"):
            dispatch.validate_cli_dispatch("codebuddy_rw", "probe", task_kind="code", role="author",
                                           reviewer="deepseek", allow_self_cli=True)

    def test_local_profile_cannot_bypass_author_gate(self):
        with self.assertRaisesRegex(ValueError, "local_script"):
            gate.check_role("codebuddy", "deepseek", task_kind="code", task_profile="local")
        with self.assertRaisesRegex(ValueError, "max_tier|can_review"):
            gate.check_role("codex", "codebuddy_ro", task_kind="code", task_profile="local")
        for options in ({"author": "codebuddy"}, {"role": "author"}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "local"):
                dispatch.validate_deepseek_dispatch("probe", task_kind="code", task_profile="local", **options)
        with patch.object(contract, "create") as create:
            result = self.invoke("pm", "start", "--task-id", "floor-bypass-local", "--task-kind", "code",
                                 "--task-profile", "local", "--author", "codebuddy", "--reviewer", "deepseek",
                                 "--goal", "g", "--scope", "s", "--deliverable", "d", "--verify", "v",
                                 "--stop", "halt", code=1)
            self.assertIn("local_script", result["reason"])
            create.assert_not_called()
            self.assertFalse((self.root / "tasks" / "floor-bypass-local").exists())

    def test_manual_start_without_profile_rejects_before_create(self):
        for author, error in (("codebuddy", "max_tier B < A"), ("aws_quick", "can_write_workspace=false")):
            with self.subTest(author=author), patch.object(contract, "create") as create:
                result = self.invoke("pm", "start", "--task-id", "floor-bypass", "--task-kind", "code",
                                     "--author", author, "--reviewer", "deepseek", "--goal", "g", "--scope", "s",
                                     "--deliverable", "d", "--verify", "v", "--stop", "halt", code=1)
                self.assertIn(error, result["reason"])
                create.assert_not_called()
                self.assertFalse((self.root / "tasks" / "floor-bypass").exists())

    def test_manual_roles_and_cards_use_the_same_floors(self):
        policy = self.team["routing_policy"]
        deepseek = self.team["members"]["deepseek"]
        for profile in ("architecture", "core_review"):
            self.assertIsNone(routing_engine.capability_error(deepseek, policy, "code", profile, reviewer=True))
            self.assertIn("deepseek", self.rank(profile)["reviewers"])
            self.assertNotIn("deepseek", self.rank(profile)["authors"])
            self.assertTrue(gate.check_role("codex", "deepseek", task_kind="code", task_profile=profile)["ok"])
        with self.assertRaisesRegex(ValueError, "max_tier"):
            gate.check_role("deepseek", "codex", task_profile="architecture")
        with patch.dict(deepseek["cli"], task_profiles={}):
            with self.assertRaisesRegex(ValueError, "missing recipe"):
                gate.check_role("deepseek", "codex", team=self.team, task_profile="development")
        with self.assertRaisesRegex(ValueError, "max_tier|can_review"):
            gate.check_role("codex", "codebuddy")
        with self.assertRaisesRegex(ValueError, "can_write_workspace"):
            gate.check_role("aws_quick", "codex", task_kind="code", task_profile="development")
        with self.assertRaisesRegex(ValueError, "task_kind"):
            gate.check_role("deepseek", "codex", task_kind="writing", task_profile="document")
        with self.assertRaisesRegex(ValueError, "task_profile"):
            gate.check_role("codex", "deepseek", task_kind="code", task_profile="typo")
        for author, reviewer in (("deepseek", "codex"), ("codebuddy", "deepseek"), ("codex", "codebuddy")):
            with self.subTest(author=author, reviewer=reviewer), patch.object(contract, "create") as create:
                result = self.invoke("pm", "start", "--task-id", "manual", "--task-kind", "code",
                                     "--task-profile", "architecture", "--author", author, "--reviewer", reviewer,
                                     "--goal", "g", "--scope", "s", "--deliverable", "d", "--verify", "v",
                                     "--stop", "halt", code=1)
                self.assertRegex(result["reason"], "max_tier|can_review")
                create.assert_not_called()

    def test_preset_card_without_scores_rechecks_capability_and_health(self):
        folder = self.card()
        original = contract.read(folder)
        self.assertNotIn("score_breakdown", original["route"])
        for author, reviewer, profile, error in (("codebuddy", "deepseek", "development", "max_tier"),
                                                  ("deepseek", "codex", "architecture", "max_tier"),
                                                  ("codex", "codebuddy", "development", "max_tier|can_review"),
                                                  ("codex", "deepseek", "bad", "档位|task_profile"),
                                                  ("codex", "deepseek", "development", "健康熔断")):
            roles = dict(original["roles"], author=author, reviewer=reviewer)
            route = dict(original["route"], **roles, member=author, channel=author + "_rw", task_profile=profile)
            data = dict(original, roles=roles, route=route)
            (folder / "contract.json").write_text(json.dumps(dict(data, sha256=contract._digest(data))))
            (folder / "brief.md").write_text(contract.render_brief(data, auto_route.render_route))
            status = cli.status()
            if error == "健康熔断":
                status["members"][reviewer]["health_circuit"] = dict(state="open")
            with self.subTest(roles=roles, profile=profile), patch.object(cli, "status", return_value=status), \
                    self.assertRaisesRegex(ValueError, error):
                auto_route.prepare_launch("sample", "test", root=self.root, dry_run=True)

    def test_review_candidates_and_capability_schema(self):
        cap = self.team["members"]["codebuddy"]["capabilities"]
        self.assertFalse(cap["can_review"])
        self.assertIsNone(cap["review_channel"])
        self.assertNotIn("codebuddy", self.team["review_candidates"])
        self.assertNotIn("codebuddy", [r["id"] for r in cli.status()["live_review_candidates"]])
        self.team["review_candidates"].append("codebuddy")
        cap["can_review"] = True
        self.assertIn("max_tier", routing_engine.capability_error(
            self.team["members"]["codebuddy"], self.team["routing_policy"], "script", "script", reviewer=True))
        live = quota.live_review_candidates(self.team, availability=self.states)
        self.assertNotIn("codebuddy", [r["id"] for r in live])
        path = self.root / "invalid.json"
        for change in (dict(can_review=True, review_channel="codebuddy_ro"),
                       dict(max_tier="C", can_review=True, review_channel="codebuddy_ro"),
                       dict(prior_scores=dict(default=75, typo=88)), dict(task_kinds=[])):
            data = json.loads(config.TEAM_FILE.read_text())
            data["members"]["codebuddy"]["capabilities"].update(change)
            path.write_text(json.dumps(data))
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "capabilities"):
                config.load_team(path)

    def test_handoff_launch_and_audit(self):
        folder = self.card()
        args = ("pm", "handoff", "--task-id", "sample")
        self.invoke(*args, code=1)
        plan = self.reject("env")
        self.assertNotEqual(plan["suggested_reviewer"], "codex")
        self.invoke(*args, "--author", "grok", "--reviewer", "codex", code=1)
        self.invoke(*args, "--author", "claude", code=1)
        self.invoke(*args, "--author", "grok", "--reviewer", "grok", code=1)
        result = self.invoke(*args, "--author", "grok", "--reviewer", "deepseek", "--reason", "outage")
        data = contract.read(folder)
        self.assertEqual(result["sha256"], contract._digest(data))
        self.assertEqual(data["handoff_history"][0]["source_attempt_id"], plan["source_attempt_id"])
        self.assertEqual(auto_route.parse_route((folder / "brief.md").read_text()), data["route"])
        self.assertEqual(dashboard._routing_detail("sample")["routing_summary"]["handoffs"], 1)
        self.assertEqual(self.invoke("pm", "run", "--task-id", "sample", "--prompt", "fix", "--dry-run")["author"], "grok")
        self.invoke(*args, code=1)
        data.pop("handoff_history")
        (folder / "contract.json").write_text(json.dumps(dict(data, sha256=contract._digest(data))))
        self.assertIn("返修不得换人", self.invoke("pm", "run", "--task-id", "sample", "--prompt", "fix",
                                            "--dry-run", code=1)["reason"])

    def test_handoff_rollback_and_circuit(self):
        folder = self.card()
        args = ("pm", "handoff", "--task-id", "sample")
        self.reject("local_fix")
        self.invoke(*args, code=1)
        self.reject("reasoning")
        with self.assertRaisesRegex(dispatch.ReworkCircuitOpen, "^rework_circuit_open:.*--author"):
            dispatch.validate_cli_dispatch("codex_rw", "fix", task_kind="code", task_profile="development",
                                           task_id="sample", reviewer="deepseek")
        before = {p: p.read_bytes() for p in folder.iterdir()}
        replace = os.replace

        def fail(src, dst):
            if dst == folder / "contract.json":
                raise OSError("commit failed")
            return replace(src, dst)

        with patch.object(os, "replace", side_effect=fail):
            self.assertIn("commit failed", self.invoke(*args, code=1)["reason"])
        self.assertEqual(before, {p: p.read_bytes() for p in folder.iterdir()})

    def test_capability_views_and_invalid_policy(self):
        data = json.loads(config.TEAM_FILE.read_text())
        path = self.root / "team.json"
        raw = data["members"]["grok"]
        raw.pop("reviewer_families", None)
        raw["capabilities"]["task_kinds"].remove("planning")
        raw["capabilities"].update(can_review=False, review_channel=None)
        path.write_text(json.dumps(data))
        team = config.load_team(path)
        self.assertNotIn("grok_ro", team["channel_routing"]["planning"])
        self.assertNotIn("grok", team["review_candidates"])
        self.assertNotIn("grok", team["members"]["grok"]["reviewer_families"])
        self.assertIn("gpt", team["members"]["grok"]["reviewer_families"])
        raw["capabilities"]["max_tier"] = "Z"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "capabilities"):
            config.load_team(path)
        raw["capabilities"]["max_tier"] = "S"
        data["routing_policy"]["bayesian_prior_k"] = 0
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "bayesian_prior_k"):
            config.load_team(path)

    def test_global_mode_and_reviewer_exemption(self):
        quota.set_execution_mode("economy")
        normal = auto_route.select_route("code", "development", reviewer="auto")
        self.assertEqual(normal["mode"], "economy")
        quota.set_execution_mode("quality")
        self.assertEqual(auto_route.select_route("code", "development")["mode"], "quality")
        before = self.rank()["reviewers"]["codex"]
        self.states["codex"]["state"] = "low_quota"
        after = self.rank()["reviewers"]["codex"]
        self.assertEqual(after["health_penalty"], -25)
        self.assertEqual(before["score"], after["score"])
        self.assertGreater(self.rank("architecture")["authors"]["codex"]["probe_bonus"], 0)

    def test_automatic_handoff_rechecks_failed_member_and_cooldown(self):
        self.card()
        self.reject("env")
        args = ("pm", "handoff", "--task-id", "sample")
        quota.set_cooldown("grok", "2099-01-01T00:00:00+08:00")
        self.invoke(*args, "--author", "grok", code=1)
        result = self.invoke(*args)
        self.assertNotIn(result["author"], ("grok", "codex", "claude"))
        self.assertNotEqual(result["reviewer"], "codex")
        self.assertEqual(result["route"]["score_breakdown"]["recommended"]["author"], result["author"])
        detail = dashboard.build_task_detail_payload("sample")
        self.assertEqual(detail["handoff_history"], result["handoff_history"])
        self.assertEqual(detail["score_breakdown"], result["route"]["score_breakdown"])
        summary = dashboard._routing_overview([dict(task_id="sample")], self.team)
        self.assertEqual(summary["sample"], detail["routing_summary"])

    def test_dynamic_mcp_channels(self):
        from cowork import mcp_server

        for func in (mcp_server.dispatch_cli, mcp_server.start_cli_job):
            with self.assertRaisesRegex(ValueError, "unknown_ro"):
                asyncio.run(func("unknown_ro", "probe"))
        with patch.object(dispatch, "_cli_specs", return_value={"extra_ro": {}}):
            mcp_server._require_cli_member("extra_ro")
        mcp_server._require_cli_member("deepseek_rw")
        mcp_server._require_cli_member("codebuddy_ro")

    def test_pm_start_explicit_author_auto_reviewer(self):
        for idx, extra in enumerate(((), ("--reviewer", "auto"))):
            task_id = f"auto-rev-{idx}"
            with self.subTest(extra=extra):
                res = self.invoke(
                    "pm", "start", "--task-id", task_id, "--task-kind", "code",
                    "--task-profile", "development", "--author", "codex", *extra,
                    "--goal", "g", "--scope", "s", "--deliverable", "d", "--verify", "v",
                    "--stop", "halt",
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["author"], "codex")
                self.assertNotIn(res["reviewer"], ("auto", "codex", "claude", "antigravity"))
                self.assertTrue(Path(res["brief"]).is_file())
        with patch.object(auto_route, "select_route", side_effect=ValueError("无可用候选")):
            res = self.invoke(
                "pm", "start", "--task-id", "auto-rev-none", "--task-kind", "code",
                "--task-profile", "development", "--author", "codex", "--reviewer", "auto",
                "--goal", "g", "--scope", "s", "--deliverable", "d", "--verify", "v",
                "--stop", "halt", code=1,
            )
            self.assertIn("无法为 codex 自动选择合法的跨家族可用复核人", res["reason"])

    def test_plan_rework_env_tier_b_singleton_fallback(self):
        self.snap["attempts"].append(dict(
            task_id="b-env", member="codebuddy", attempt_id="b1",
            task_kind="script", task_profile="script", outcome="ok", ts=self.now.isoformat(),
        ))
        self.snap["acceptances"].append(dict(
            task_id="b-env", member="codebuddy", source_attempt_id="b1",
            outcome="failed", rework_type="env", reviewer="codex", ts=self.now.isoformat(),
        ))
        retry = routing_engine.plan_rework("b-env", self.snap, self.team, now=self.now, states=self.states,
                                           pm="antigravity")
        self.assertEqual(retry["strategy"], "retry_same_author_env")
        self.assertEqual(retry["suggested_author"], "codebuddy")
        self.assertIsNotNone(retry["suggested_reviewer"])
        self.assertNotEqual(self.team["members"][retry["suggested_reviewer"]]["family"],
                            self.team["members"]["codebuddy"]["family"])

        unavailable = {m: dict(s) for m, s in self.states.items()}
        unavailable["codebuddy"] = dict(available=False, state="paused")
        escalated = routing_engine.plan_rework("b-env", self.snap, self.team, now=self.now, states=unavailable,
                                               pm="antigravity")
        self.assertEqual(escalated["strategy"], "escalate_tier_env")
        self.assertIsNotNone(escalated["suggested_author"])
        self.assertNotEqual(escalated["suggested_author"], "codebuddy")
        self.assertIsNotNone(escalated["suggested_reviewer"])

    def test_check_delivery_enforces_tier_gate_for_author(self):
        folder = self.root / "tier-delivery"
        folder.mkdir()
        brief = folder / "brief.md"
        author_log = folder / "author.log"
        review_file = folder / "review.md"
        brief.write_text("# tier-delivery\ncode\nPM antigravity · 主写 codebuddy · 复核 codex\n", encoding="utf-8")
        author_log.write_text("done\n", encoding="utf-8")
        review_file.write_text("VERDICT: PASS\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "max_tier B < A"):
            gate.check_delivery(
                folder, "codebuddy", "codex", author_log, review_file,
                task_kind="code", team=self.team,
            )
        verify = folder / "verify.json"
        verify.write_text(json.dumps({"ok": True, "returncode": 0}), encoding="utf-8")
        card_data = dict(
            version=1, task_id="tier-delivery-card", task_kind="code", route=None, cwd=str(self.root),
            goal="g", outputs="o", scope="s", stop_conditions="halt",
            roles=dict(pm="antigravity", author="codebuddy", reviewer="codex"),
            review=contract._REVIEW, checks=contract._checks("code", "test"),
        )
        card_dir = self.root / "tasks" / "tier-delivery-card"
        card_dir.mkdir(parents=True)
        (card_dir / "contract.json").write_text(json.dumps(dict(card_data, sha256=contract._digest(card_data))))
        (card_dir / "brief.md").write_text(contract.render_brief(card_data, auto_route.render_route))
        with self.assertRaisesRegex(gate.GateInputError, "max_tier B < A"):
            gate.check_delivery(
                card_dir, "codebuddy", "codex", author_log, review_file,
                task_kind="code", task_id="tier-delivery-card", attempt_id="att-1",
                team=self.team, verify_evidence=verify,
            )

    def test_manual_pm_start_persists_task_profile_for_delivery_gate(self):
        self.invoke(
            "pm", "start", "--task-id", "manual-b-tier", "--task-kind", "code",
            "--task-profile", "simple_fix", "--author", "codebuddy", "--reviewer", "codex",
            "--goal", "g", "--scope", "s", "--deliverable", "d", "--verify", "v",
            "--stop", "halt",
        )
        card_dir = self.root / "tasks" / "manual-b-tier"
        saved = contract.read(card_dir)
        self.assertEqual(saved["task_profile"], "simple_fix")
        author_log = card_dir / "author.log"
        review_file = card_dir / "review.md"
        verify = card_dir / "verify.json"
        delivered = card_dir / "solution.py"
        author_log.write_text("done\n", encoding="utf-8")
        review_file.write_text("VERDICT: PASS\n", encoding="utf-8")
        verify.write_text(json.dumps({"ok": True, "returncode": 0}), encoding="utf-8")
        delivered.write_text("def solve() -> int:\n    return 1\n", encoding="utf-8")
        att_id = budget.begin_dispatch(
            member="codebuddy", task_kind="code", task_profile="simple_fix",
            task_id="manual-b-tier", prompt_chars=10, team=self.team,
        )
        budget.finish_dispatch(att_id, outcome="ok")
        rev_id = budget.begin_dispatch(
            member="codex", task_kind="code_review", task_profile="code_review",
            task_id="manual-b-tier", prompt_chars=10, team=self.team,
        )
        budget.finish_dispatch(rev_id, outcome="ok")
        from cowork import verification

        with patch.object(verification, "verify", return_value={"ok": True}), \
                patch.object(gate, "_bind_review", return_value=rev_id):
            res = gate.check_delivery(
                card_dir, "codebuddy", "codex", author_log, review_file,
                task_kind="code", task_id="manual-b-tier", attempt_id=att_id,
                team=self.team, verify_evidence=verify, delivery_files=[delivered],
            )
        self.assertTrue(res["ok"])

    def test_explicit_non_pm_author_not_overwritten_by_direct_mode(self):
        import copy

        states = copy.deepcopy(self.states)
        states["codex"] = dict(states["codex"], available=False, state="cooldown")
        status = dict(
            pm="codex",
            members=states,
            live_routing=dict(code=dict(available=["codebuddy_rw", "deepseek", "grok", "claude"], low_quota=[])),
        )
        with patch.object(config, "resolve_main_cli", return_value="codex"), \
                patch.object(cli, "status", return_value=status), \
                patch.object(quota, "_read_cached_quota_windows", return_value={}):
            route = auto_route.select_route(
                task_kind="code",
                task_profile="simple_fix",
                reviewer="auto",
                author="codebuddy",
                delegate=False,
                root=self.root,
                cwd=str(self.root),
            )
        self.assertEqual(route["author"], "codebuddy")
        self.assertNotEqual(route["reviewer"], "codex")
        self.assertNotEqual(route["reviewer"], "codebuddy")
