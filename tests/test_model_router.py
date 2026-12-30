import unittest
from datetime import datetime, timezone

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from agent_handoff.agent_quota import ModelCatalog, parse_usage
from agent_handoff.model_router import NoModelAvailable, RouterConfig, choose_model, keep_only
from test_agent_quota import MODELS, USAGE

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
CATALOG = ModelCatalog.parse(MODELS)
SNAPSHOT = parse_usage(USAGE)  # Gemini ~97% / 99%; Claude and GPT 48% weekly

CONFIG = RouterConfig(
    tiers={
        "strong": [["gemini-4-neon-high", "claude-opus-5-5-high"]],
        "balanced": [["claude-sonnet-5-5-low", "gemini-4-hydrogen-low"]],
        "fast": [["gemini-3.8-flash-medium"], ["gpt-oss-120b-medium"]],
    },
    role_tiers={"planner": "strong", "implementer": "balanced", "verifier": "strong", "recorder": "fast"},
)


def pick(role="implementer", tier=None, snapshot=SNAPSHOT, blocked=(), config=CONFIG):
    return choose_model(config, role=role, tier=tier, snapshot=snapshot, catalog=CATALOG, blocked=set(blocked), now=NOW)


class ChooseModelTest(unittest.TestCase):
    def test_the_role_decides_the_tier(self):
        self.assertEqual(pick("verifier").tier, "strong")
        self.assertEqual(pick("recorder").tier, "fast")
        self.assertEqual(pick("implementer").tier, "balanced")

    def test_among_equals_the_group_with_more_room_wins(self):
        # Claude and GPT is at 48% a week, Gemini at 97%: the scarcer group is spared.
        got = pick("verifier")
        self.assertEqual(got.model, "gemini-4-neon-high")
        self.assertIn("Gemini Models", got.reason)

    def test_a_group_below_the_reserve_is_skipped(self):
        spent = parse_usage(USAGE.replace("0.971", "0.04"))
        got = pick("verifier", snapshot=spent)
        self.assertEqual(got.model, "claude-opus-5-5-high")

    def test_a_reactively_blocked_model_is_skipped(self):
        self.assertEqual(pick("verifier", blocked=["gemini-4-neon-high"]).model, "claude-opus-5-5-high")

    def test_an_exhausted_tier_is_downgraded_for_auto_and_says_so(self):
        got = pick("verifier", blocked=["gemini-4-neon-high", "claude-opus-5-5-high"])
        self.assertEqual(got.tier, "balanced")
        self.assertTrue(got.downgraded)
        self.assertIn("downgraded", got.reason)

    def test_a_tier_the_user_asked_for_is_never_downgraded(self):
        with self.assertRaises(NoModelAvailable) as raised:
            pick("recorder", tier="strong", blocked=["gemini-4-neon-high", "claude-opus-5-5-high"])
        self.assertIn("strong", str(raised.exception))

    def test_a_tier_the_user_asked_for_overrides_the_role(self):
        self.assertEqual(pick("recorder", tier="strong").tier, "strong")

    def test_ranks_are_tried_in_order(self):
        got = pick("recorder", blocked=["gemini-3.8-flash-medium"])
        self.assertEqual(got.model, "gpt-oss-120b-medium")

    def test_without_a_reading_the_first_listed_model_is_used(self):
        got = pick("verifier", snapshot=None)
        self.assertEqual(got.model, "gemini-4-neon-high")
        self.assertIn("quota unknown", got.reason)

    def test_a_model_the_reading_does_not_know_is_still_allowed(self):
        config = RouterConfig(tiers={"fast": [["mystery-1"]]}, role_tiers={"recorder": "fast"})
        self.assertEqual(pick("recorder", config=config).model, "mystery-1")

    def test_unknown_quota_does_not_beat_a_verified_model_in_a_later_rank(self):
        config = RouterConfig(tiers={"balanced": [["mystery-1"], ["claude-sonnet-5-5-low"]]})
        self.assertEqual(pick(config=config).model, "claude-sonnet-5-5-low")

    def test_a_role_without_a_tier_uses_the_balanced_one(self):
        self.assertEqual(pick("researcher").tier, "balanced")

    def test_everything_exhausted_is_an_error_that_names_the_cause(self):
        everything = [m for rank in sum(CONFIG.tiers.values(), []) for m in rank]
        with self.assertRaises(NoModelAvailable):
            pick("recorder", blocked=everything)

    def test_a_low_reading_without_a_reset_time_is_still_below_the_reserve(self):
        low_claude = parse_usage(USAGE.replace("0.9657", "0.03"))
        with self.assertRaises(NoModelAvailable):
            pick(tier="strong", snapshot=low_claude, blocked=["gemini-4-neon-high"])

    def test_the_reserve_applies_to_the_five_hour_window_too(self):
        low_five = parse_usage(USAGE.replace("0.9899", "0.03"))
        self.assertEqual(pick("verifier", snapshot=low_five).model, "claude-opus-5-5-high")

    def test_missing_catalog_models_with_explicit_tier_explains_account_does_not_offer_them(self):
        partial = ModelCatalog.parse("other-model-high\tOther Model (High)")
        with self.assertRaises(NoModelAvailable) as raised:
            choose_model(CONFIG, role="recorder", tier="strong", snapshot=SNAPSHOT, catalog=partial,
                         blocked=set(), now=NOW, allow_unknown=False)
        message = str(raised.exception)
        self.assertIn("does not offer any strong model", message)
        self.assertIn("gemini-4-neon-high, claude-opus-5-5-high", message)
        self.assertIn("check model_tiers for this profile", message)

    def test_missing_catalog_models_with_fallback_explains_account_does_not_offer_them(self):
        partial = ModelCatalog.parse("other-model-high\tOther Model (High)")
        with self.assertRaises(NoModelAvailable) as raised:
            choose_model(CONFIG, role="verifier", tier=None, snapshot=SNAPSHOT, catalog=partial,
                         blocked=set(), now=NOW, allow_unknown=False)
        message = str(raised.exception)
        self.assertIn("does not offer any strong model", message)
        for model in ("gemini-4-neon-high", "claude-opus-5-5-high", "claude-sonnet-5-5-low",
                      "gemini-4-hydrogen-low", "gemini-3.8-flash-medium", "gpt-oss-120b-medium"):
            self.assertIn(model, message)
        self.assertIn("check model_tiers for this profile", message)

    def test_catalog_with_one_offered_model_out_of_quota_keeps_quota_message(self):
        one_offered = ModelCatalog.parse("claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)")
        spent = parse_usage(USAGE.replace("0.4828", "0.02"))
        with self.assertRaises(NoModelAvailable) as fallback_err:
            choose_model(CONFIG, role="verifier", tier=None, snapshot=spent, catalog=one_offered,
                         blocked=set(), now=NOW, allow_unknown=False)
        self.assertEqual(str(fallback_err.exception), "no strong model has quota left (lower tiers are exhausted too)")
        with self.assertRaises(NoModelAvailable) as explicit_err:
            choose_model(CONFIG, role="recorder", tier="balanced", snapshot=spent, catalog=one_offered,
                         blocked=set(), now=NOW, allow_unknown=False)
        self.assertEqual(str(explicit_err.exception), "no balanced model has quota left")

    def test_unreadable_catalog_keeps_quota_message(self):
        for unreadable in (ModelCatalog({}), None):
            with self.assertRaises(NoModelAvailable) as raised:
                choose_model(CONFIG, role="recorder", tier="strong", snapshot=SNAPSHOT, catalog=unreadable,
                             blocked=set(), now=NOW, allow_unknown=False)
            self.assertEqual(str(raised.exception), "no strong model has quota left")


class KeepOnlyTest(unittest.TestCase):
    def test_a_family_keeps_its_models_in_their_tiers_and_ranks(self):
        config = RouterConfig(tiers={"strong": [["gemini-4-neon-high", "claude-opus-5-5-high"], ["gemini-4-carbon-high"]],
                                     "fast": [["claude-sonnet-5-5-low"]]}, role_tiers={"planner": "strong"})
        kept = keep_only(config, "gemini", CATALOG)
        self.assertEqual(kept.tiers, {"strong": [["gemini-4-neon-high"], ["gemini-4-carbon-high"]]})
        self.assertEqual(kept.role_tiers, {"planner": "strong"})

    def test_a_locked_family_never_falls_over_to_another_one(self):
        spent = parse_usage(USAGE.replace("0.971", "0.04"))
        self.assertEqual(pick("verifier", snapshot=spent).model, "claude-opus-5-5-high")
        with self.assertRaises(NoModelAvailable):
            pick("verifier", snapshot=spent, config=keep_only(CONFIG, "gemini", CATALOG))

    def test_a_prefix_only_matches_whole_words_of_the_id(self):
        with self.assertRaises(NoModelAvailable):
            keep_only(CONFIG, "gem", CATALOG)

    def test_an_exact_id_is_used_for_every_role_even_when_only_the_account_lists_it(self):
        config = RouterConfig(tiers={"strong": [["gemini-4-neon-high"]], "balanced": [["gemini-4-hydrogen-low"]]},
                              role_tiers=CONFIG.role_tiers)
        kept = keep_only(config, "claude-opus-5-5-high", CATALOG)
        self.assertEqual(pick("implementer", config=kept).model, "claude-opus-5-5-high")

    def test_a_name_nobody_offers_is_refused_by_name(self):
        with self.assertRaises(NoModelAvailable) as raised:
            keep_only(CONFIG, "claude-opus-9", CATALOG)
        self.assertIn("claude-opus-9", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
