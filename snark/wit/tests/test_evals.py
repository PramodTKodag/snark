from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
from wit.evals import GOLDEN_CASES, EvalCase, check_response
from wit.management.commands.seed_personas import PERSONAS

STOCK_FILLER = ("cosmic", "galactic", "pizza compatibility")


class TestCheckResponse:
    def test_clean_response_passes(self):
        case = EvalCase(
            persona="rate-anything",
            user_input="pineapple on pizza",
            must_start_with=r"RATING: \d+(\.\d+)?/10",
            max_sentences=3,
            must_mention=("pineapple",),
            banned=STOCK_FILLER,
        )
        text = "RATING: 7/10 Pineapple brings sweetness the crust never asked for."
        assert check_response(case, text) == []

    def test_wrong_prefix_fails(self):
        case = EvalCase(
            persona="worth-it",
            user_input="learning ukulele",
            must_start_with=r"VERDICT: (YES|NO)",
        )
        failures = check_response(case, "Maybe. Ukuleles are small.")
        assert any("start" in f for f in failures)

    def test_too_many_sentences_fails(self):
        case = EvalCase(persona="hot-take", user_input="tabs", max_sentences=1)
        failures = check_response(case, "Tabs win. Spaces lose. Obviously.")
        assert any("sentence" in f for f in failures)

    def test_missing_subject_fails(self):
        case = EvalCase(
            persona="rate-anything",
            user_input="pineapple on pizza",
            must_mention=("pineapple", "pizza"),
        )
        failures = check_response(case, "RATING: 8/10 Scored by the moon.")
        assert any("mention" in f for f in failures)

    def test_any_one_mention_is_enough(self):
        case = EvalCase(
            persona="rate-anything",
            user_input="pineapple on pizza",
            must_mention=("pineapple", "pizza"),
        )
        assert check_response(case, "RATING: 8/10 Pizza tolerates it.") == []

    def test_banned_filler_fails(self):
        case = EvalCase(
            persona="worth-it",
            user_input="rewriting in Rust",
            banned=STOCK_FILLER,
        )
        failures = check_response(case, "VERDICT: NO Cosmic alignment says no.")
        assert any("cosmic" in f for f in failures)

    def test_banned_word_allowed_when_the_input_uses_it(self):
        case = EvalCase(
            persona="rate-anything",
            user_input="galactic empire",
            banned=STOCK_FILLER,
        )
        assert check_response(case, "RATING: 6/10 The galactic part is fine.") == []

    def test_empty_response_fails(self):
        case = EvalCase(persona="roast", user_input="Dave")
        assert check_response(case, "   ") == ["response is empty"]


class TestGoldenCases:
    def test_cases_reference_seeded_personas(self):
        seeded = {p["slug"] for p in PERSONAS}
        assert {c.persona for c in GOLDEN_CASES} <= seeded

    def test_cases_are_not_empty(self):
        assert len(GOLDEN_CASES) >= 6


class TestPersonaPromptQuality:
    """Lint the seeded prompts for the directives that caused weak output."""

    def _persona(self, slug):
        return next(p for p in PERSONAS if p["slug"] == slug)

    def _text(self, slug):
        persona = self._persona(slug)
        return (persona["system_prompt"] + " " + " ".join(persona["rules"])).lower()

    @pytest.mark.parametrize("slug", ["rate-anything", "worth-it"])
    def test_scoring_personas_do_not_prescribe_stock_metrics(self, slug):
        text = self._text(slug)
        assert "cosmic" not in text
        assert "pizza" not in text

    def test_roast_does_not_force_puns_on_the_name(self):
        rules = self._persona("roast")["rules"]
        assert not any("wordplay and puns" in r.lower() for r in rules)

    def test_roast_asks_for_specific_detail(self):
        assert "specific" in self._text("roast")


@pytest.mark.django_db
class TestRunEvalsCommand:
    def _run(self, texts):
        out = StringIO()
        with patch("wit.management.commands.run_evals.WitService") as service:
            service.generate.side_effect = [
                {"response": t, "persona": "p", "cached": False} for t in texts
            ]
            call_command("run_evals", "--persona", "hot-take", stdout=out)
        return out.getvalue()

    def test_passing_run_reports_pass(self):
        hot_take_cases = [c for c in GOLDEN_CASES if c.persona == "hot-take"]
        texts = ["Tabs and spaces are both fine."] * len(hot_take_cases)
        output = self._run(texts)
        assert "PASS" in output
        assert "FAIL" not in output

    def test_failing_run_raises_command_error(self):
        hot_take_cases = [c for c in GOLDEN_CASES if c.persona == "hot-take"]
        texts = ["One. Two. Three. Four."] * len(hot_take_cases)
        with pytest.raises(CommandError):
            self._run(texts)

    def test_unknown_persona_filter_raises(self):
        with pytest.raises(CommandError):
            call_command("run_evals", "--persona", "nope")
