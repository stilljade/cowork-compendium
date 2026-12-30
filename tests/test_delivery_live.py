import copy
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from tests import pilot_scripts
from unittest.mock import MagicMock, patch

SCRIPT_PATH = pilot_scripts() / "delivery_live.py"
SCRIPTS_DIR = SCRIPT_PATH.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import delivery_eval as real_delivery_eval


def _load_delivery_live(mock_modules):
    spec = importlib.util.spec_from_file_location("_test_delivery_live_mod", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, mock_modules):
        spec.loader.exec_module(mod)
    return mod


def _make_fake_env(
    dm,
    team,
    cached_quotas,
    quota_sources = None,
    channel_map = None,
    recommend_return = None,
    eval_module=None,
):
    quota_sources = quota_sources or {}
    channel_map = channel_map or {}

    decision_pilot = types.ModuleType("decision_pilot")
    cowork = types.ModuleType("cowork")
    cowork_cli = types.ModuleType("cowork.cli")
    cowork_config = types.ModuleType("cowork.config")
    cowork_quota = types.ModuleType("cowork.quota")
    cowork_pq = types.ModuleType("cowork.provider_quota")
    delivery_eval = eval_module or types.ModuleType("delivery_eval")

    def resolve_member_id(ch, t=None):
        if ch in channel_map:
            return channel_map[ch]
        members = (t or team or {}).get("members") or {}
        if ch in members:
            return ch
        for ident, cfg in members.items():
            variants = (cfg.get("cli") or {}).get("variants") or {}
            if ch in variants or ch in cfg.get("aliases", ()):
                return ident
        raise ValueError(f"unknown member or variant: {ch}")

    cowork_cli.status = MagicMock(return_value=dm)
    cowork_config.load_team = MagicMock(return_value=team)
    cowork_config.resolve_member_id = MagicMock(side_effect=resolve_member_id)
    cowork_config.resolve_quota_source = MagicMock(side_effect=lambda mid, t=None: quota_sources.get(mid))
    cowork_quota.apply_member_modes = MagicMock(side_effect=lambda t: t)
    cowork_pq.get_cached_quotas = MagicMock(return_value=cached_quotas)
    cowork_pq.refresh_quotas = MagicMock(side_effect=AssertionError("must not refresh"))
    if eval_module is None:
        delivery_eval.recommend = MagicMock(
            return_value=recommend_return or {"selected": "codex", "reason": "best_score"}
        )

    cowork.cli = cowork_cli
    cowork.config = cowork_config
    cowork.quota = cowork_quota
    cowork.provider_quota = cowork_pq

    modules = {
        "decision_pilot": decision_pilot,
        "cowork": cowork,
        "cowork.cli": cowork_cli,
        "cowork.config": cowork_config,
        "cowork.quota": cowork_quota,
        "cowork.provider_quota": cowork_pq,
        "delivery_eval": delivery_eval,
    }
    mod = _load_delivery_live(modules)
    return mod, modules


def _base_team():
    return {
        "members": {
            "claude": {
                "family": "anthropic",
                "cli": {"task_profiles": {"deep_code": {"model": "gpt-5-pro[1M]", "effort": "high"}}},
            },
            "codex": {
                "family": "openai",
                "cli": {"task_profiles": {"deep_code": {"model": "gpt-5-pro", "effort": "high"}}},
            },
            "gemini_pi": {
                "family": "google",
                "cli": {"task_profiles": {"deep_code": {"model": "gemini-2.5-pro", "effort": "medium"}}},
            },
            "grok_ro": {
                "family": "xai",
                "cli": {"task_profiles": {"deep_code": {"model": "grok-3", "effort": "high"}}},
            },
        }
    }


class TestDeliveryLive(unittest.TestCase):
    def test_filters_pm_ro_reviewers_recipes_and_attaches_pm_quota(self):
        dm = {
            "pm": "claude",
            "live_routing": {
                "code": {"available": ["claude", "grok_ro", "codex_rw", "gemini_pi"]},
            },
            "live_review_candidates": [
                {"id": "claude", "family": "anthropic", "state": "available"},
                {"id": "grok_ro", "family": "xai", "state": "available"},
                {"id": "codex", "family": "openai", "state": "cooldown"},
            ],
        }
        report = {
            "version": 2,
            "groups": [
                {"member": "codex", "model": "gpt-5-pro", "effective_effort": "high", "score": 0.9},
                {"member": "codex", "model": "gpt-5-pro", "effective_effort": "low", "effort": "high", "score": 0.5},
                {"member": "codex", "model": "gpt-5", "effort": "high", "score": 0.8},
                {"member": "gemini_pi", "model": "gemini-2.5-pro", "effort": "medium", "score": 0.85},
                {"member": "claude", "model": "gpt-5-pro[1M]", "effective_effort": "high", "score": 0.95},
            ],
        }
        original_report = copy.deepcopy(report)
        mod, mocks = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={"anthropic_pool": {"remaining_ratio": 0.72, "fresh": True}},
            quota_sources={"claude": "anthropic_pool"},
            channel_map={"claude": "claude", "codex_rw": "codex", "gemini_pi": "gemini_pi"},
        )

        res = mod.live_advice(report, "code", "deep_code", "team", risk="medium", verifiability="high")

        self.assertEqual(report, original_report)
        self.assertEqual(res["selected"], "codex")
        self.assertEqual(res["reason"], "best_score")
        self.assertEqual(res["pm"], "claude")
        self.assertEqual(res["pm_remaining_ratio"], 0.72)
        self.assertEqual(
            res["available_recipes"],
            {
                "codex": {"model": "gpt-5-pro", "effort": "high"},
                "gemini_pi": {"model": "gemini-2.5-pro", "effort": "medium"},
            },
        )
        rec_mock = mocks["delivery_eval"].recommend
        rec_mock.assert_called_once()
        args, kwargs = rec_mock.call_args
        self.assertEqual(args[1:], ("code", "deep_code", "team"))
        self.assertEqual(kwargs["risk"], "medium")
        self.assertEqual(kwargs["verifiability"], "high")
        self.assertEqual(kwargs["candidates"], ["codex", "gemini_pi"])
        self.assertEqual(
            args[0]["groups"],
            [
                {"member": "codex", "model": "gpt-5-pro", "effective_effort": "high", "score": 0.9},
                {"member": "gemini_pi", "model": "gemini-2.5-pro", "effort": "medium", "score": 0.85},
            ],
        )
        self.assertEqual(args[0]["version"], 2)
        mocks["cowork.provider_quota"].refresh_quotas.assert_not_called()

    def test_excludes_writer_without_cross_family_live_reviewer(self):
        dm = {
            "pm": "claude",
            "live_routing": {"code": {"available": ["codex", "gemini_pi"]}},
            "live_review_candidates": [
                {"id": "codex", "family": "openai", "state": "available"},
                {"id": "claude", "family": "anthropic", "state": "paused"},
            ],
        }
        mod, mocks = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={},
            recommend_return={"selected": "gemini_pi", "reason": "only_live"},
        )
        res = mod.live_advice({"groups": []}, "code", "deep_code", "team")
        self.assertEqual(res["selected"], "gemini_pi")
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], ["gemini_pi"])

    def test_explicit_reviewer_restricts_to_that_cross_family_id(self):
        dm = {
            "pm": "claude",
            "live_routing": {"code": {"available": ["codex", "gemini_pi"]}},
            "live_review_candidates": [
                {"id": "claude", "family": "anthropic", "state": "available"},
                {"id": "gemini_pi", "family": "google", "state": "available"},
                {"id": "codex", "family": "openai", "state": "cooldown"},
            ],
        }
        mod, mocks = _make_fake_env(dm=dm, team=_base_team(), cached_quotas={})

        mod.live_advice({"groups": []}, "code", "deep_code", "team", reviewer="gemini_pi")
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], ["codex"])

        mod.live_advice({"groups": []}, "code", "deep_code", "team", reviewer="codex")
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], [])

        res_pm_reviewer = mod.live_advice(
            {"groups": []}, "code", "deep_code", "quality", reviewer="claude"
        )
        self.assertIsNone(res_pm_reviewer["selected"])
        self.assertEqual(res_pm_reviewer["candidates"], [])
        self.assertEqual(res_pm_reviewer["reason_code"], "reviewer_is_pm")
        self.assertTrue(res_pm_reviewer["fallback_to_preset"])
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], [])

    def test_low_quota_and_unavailable_reviewers_with_and_without_explicit_id(self):
        for status, expected in (
            ({"state": "low_quota", "avoid_recommended": True}, ["codex"]),
            ({"state": "low_quota", "available": True}, ["codex"]),
            ({"state": "cooldown"}, []),
            ({"state": "paused"}, []),
            ({"state": "available", "available": False}, []),
            ({"state": "low_quota", "available": False}, []),
        ):
            dm = {
                "pm": "claude",
                "live_routing": {"code": {"available": ["codex"], "low_quota": ["gemini_pi"]}},
                "live_review_candidates": [{"id": "grok_ro", "family": "xai", **status}],
            }
            mod, mocks = _make_fake_env(dm=dm, team=_base_team(), cached_quotas={})
            for reviewer in ("grok_ro", None):
                with self.subTest(reviewer=reviewer, **status):
                    res = mod.live_advice({"groups": []}, "code", "deep_code", "quality", reviewer=reviewer)
                    self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], expected)
                    self.assertEqual(list(res["available_recipes"]), expected)

    def test_pm_self_review_is_never_selected_as_cross_family_reviewer(self):
        dm = {
            "pm": "claude",
            "live_routing": {"code": {"available": ["codex", "gemini_pi"]}},
            "live_review_candidates": [
                {"id": "claude", "family": "anthropic", "state": "available"},
            ],
        }
        mod, mocks = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={},
            recommend_return={"selected": "codex", "reason": "would_select_deepseek"},
        )
        res = mod.live_advice({"groups": []}, "code", "deep_code", "quality")
        self.assertIsNone(res["selected"])
        self.assertEqual(res["candidates"], [])
        self.assertTrue(res["fallback_to_preset"])
        self.assertTrue(res["observation_only"])
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], [])

    def test_candidates_filtering_and_empty_list(self):
        dm = {
            "pm": "claude",
            "live_routing": {"code": {"available": ["codex", "gemini_pi"]}},
            "live_review_candidates": [
                {"id": "claude", "family": "anthropic", "state": "available"},
                {"id": "codex", "family": "openai", "state": "available"},
            ],
        }
        mod, mocks = _make_fake_env(dm=dm, team=_base_team(), cached_quotas={})

        mod.live_advice({"groups": []}, "code", "deep_code", "team", candidates=["gemini_pi", "claude"])
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], ["gemini_pi"])

        mod.live_advice({"groups": []}, "code", "deep_code", "team", candidates=[])
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], [])

    def test_pm_quota_fallback_stale_and_zero_ratio(self):
        dm = {
            "pm": "claude",
            "live_routing": {"code": {"available": ["codex"]}},
            "live_review_candidates": [{"id": "claude", "family": "anthropic", "state": "available"}],
        }

        mod, _ = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={"claude": {"remaining_ratio": 0.0, "fresh": True}},
        )
        self.assertEqual(mod.live_advice({"groups": []}, "code", "deep_code", "team")["pm_remaining_ratio"], 0.0)

        mod, _ = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={"claude": {"remaining_ratio": 0.5, "fresh": False}},
        )
        self.assertIsNone(mod.live_advice({"groups": []}, "code", "deep_code", "team")["pm_remaining_ratio"])

        mod, _ = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={"claude": {"remaining_ratio": 0.4, "stale": False}},
            quota_sources={"claude": "missing_pool"},
        )
        self.assertEqual(mod.live_advice({"groups": []}, "code", "deep_code", "team")["pm_remaining_ratio"], 0.4)

        dm_no_pm = {**dm, "pm": None}
        mod, _ = _make_fake_env(dm=dm_no_pm, team=_base_team(), cached_quotas={"claude": {"remaining_ratio": 0.8}})
        self.assertIsNone(mod.live_advice({"groups": []}, "code", "deep_code", "team")["pm_remaining_ratio"])

    def test_deterministic_unknown_members_pm_missing_and_unknown_scope_fall_back(self):
        dm = {
            "pm": "claude",
            "live_routing": {
                "deterministic": {"available": ["local_script"]},
                "code": {"available": ["codex", "gemini_pi"]},
            },
            "live_review_candidates": [
                {"id": "claude", "family": "anthropic", "state": "available"},
                {"id": "gemini_pi", "family": "google", "state": "available"},
            ],
        }
        mod, mocks = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={},
            recommend_return={"selected": "codex", "reason": "would_expand"},
        )
        for kind in ("deterministic",):
            res = mod.live_advice({"groups": []}, kind, "deep_code", "quality")
            self.assertIsNone(res["selected"])
            self.assertEqual(res["candidates"], [])
            self.assertTrue(res["fallback_to_preset"] and res["observation_only"])
            self.assertEqual(res["available_recipes"], {})
            self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], [])

        dm_missing_pm = {
            **dm,
            "pm": None,
            "live_routing": {"code": {"available": ["codex", "gemini_pi"]}},
        }
        mod, mocks = _make_fake_env(
            dm=dm_missing_pm,
            team=_base_team(),
            cached_quotas={},
            recommend_return={"selected": "codex", "reason": "would_expand"},
        )
        res = mod.live_advice({"groups": []}, "code", "deep_code", "quality")
        self.assertIsNone(res["selected"])
        self.assertEqual(res["candidates"], [])
        self.assertTrue(res["fallback_to_preset"])
        self.assertIsNone(res["pm"])
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], [])

        mod, mocks = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={},
            recommend_return={"selected": "gemini_pi", "reason": "should_be_ignored"},
        )
        res = mod.live_advice({"groups": []}, "code", "deep_code", "quality", reviewer="ghost")
        self.assertIsNone(res["selected"])
        self.assertEqual(res["candidates"], [])
        self.assertEqual(res["reason_code"], "unknown_reviewer")
        self.assertTrue(res["fallback_to_preset"])
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], [])

        mod, mocks = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={},
            recommend_return={"selected": "codex", "reason": "keep"},
        )
        mod.live_advice({"groups": []}, "code", "deep_code", "quality", candidates=["ghost"])
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], [])
        mod.live_advice({"groups": []}, "code", "deep_code", "quality", candidates=["codex", "ghost"])
        self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], ["codex"])

    def test_pure_review_task_kinds_are_excluded(self):
        dm = {
            "pm": "claude",
            "live_routing": {
                "doc_review": {"available": ["claude", "codex"]},
                "second_opinion": {"available": ["claude", "codex"]},
            },
            "live_review_candidates": [{"id": "claude", "family": "anthropic", "state": "available"}],
        }
        mod, mocks = _make_fake_env(
            dm=dm,
            team=_base_team(),
            cached_quotas={},
            recommend_return={"selected": "codex", "reason": "should_not_select"},
        )
        for kind in ("doc_review", "second_opinion"):
            res = mod.live_advice({"groups": []}, kind, "deep_code", "quality")
            self.assertIsNone(res["selected"])
            self.assertEqual(res["candidates"], [])
            self.assertEqual(res["reason_code"], "review_only_task")
            self.assertTrue(res["fallback_to_preset"])
            self.assertEqual(res["available_recipes"], {})
            self.assertEqual(mocks["delivery_eval"].recommend.call_args.kwargs["candidates"], [])

    def test_real_recommend_preserves_unknown_escape_without_cross_group(self):
        dm = {
            "pm": "claude",
            "live_routing": {"code": {"available": ["codex"]}},
            "live_review_candidates": [{"id": "gemini_pi", "family": "google", "state": "available"}],
        }
        team = _base_team()
        team["members"]["codex"]["cli"]["task_profiles"]["development"] = {
            "model": "gpt-5-pro", "effort": "high",
        }
        base_group = {
            "member": "codex",
            "model": "gpt-5-pro",
            "effective_effort": "high",
            "task_kind": "code",
            "settled_tasks": 3,
            "qualified_tasks": 3,
            "state_counts": {"escaped": 0},
            "cost": {
                "measured_settled_tasks": 3,
                "measured_qualified_tasks": 3,
                "net_input_per_qualified": 10.0,
            },
            "net_input_per_qualified": 10.0,
            "delivery_rate": {"numerator": 3, "denominator": 3, "unknown": 0, "rate": 1.0},
            "first_pass_rate": {"numerator": 3, "denominator": 3, "unknown": 0, "rate": 1.0},
            "human_intervention_rate": {
                "numerator": 0, "denominator": 3, "unknown": 0, "rate": 0.0,
            },
        }
        unvisited = dict(
            base_group,
            task_profile="deep_code",
            escape_rate={"numerator": 0, "denominator": 0, "unknown": 8, "rate": None},
        )
        known = dict(
            base_group,
            task_profile="development",
            escape_rate={"numerator": 0, "denominator": 3, "unknown": 0, "rate": 0.0},
        )
        report = {"groups": [unvisited, known]}
        mod, _ = _make_fake_env(
            dm=dm,
            team=team,
            cached_quotas={},
            eval_module=real_delivery_eval,
        )
        self.assertFalse(hasattr(mod, "_matching_group"))
        self.assertFalse(hasattr(mod, "fix_escape_unknown_reason"))

        dev = mod.live_advice(report, "code", "development", "quality")
        self.assertEqual(dev["selected"]["member"], "codex")
        self.assertIn("漏放 0", dev["reason"])
        self.assertNotIn("漏放 未知", dev["reason"])

        deep = mod.live_advice(report, "code", "deep_code", "quality")
        self.assertEqual(deep["selected"]["member"], "codex")
        self.assertIn("漏放 未知", deep["reason"])
        self.assertNotIn("漏放 0", deep["reason"])


if __name__ == "__main__":
    unittest.main()
