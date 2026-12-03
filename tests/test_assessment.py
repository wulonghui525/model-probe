"""Small offline evidence checks for the product's explicit mismatch screening rule."""

from copy import deepcopy
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from assessment import assess_fingerprint


def scored(*rows):
    """Create a closed-reference distribution, not a simulated claim about a real supplier."""
    return {"decision": "scored", "used_outputs": 3,
            "results": [{"model": name, "display_name": name, "probability": weight} for name, weight in rows]}


def invalid_attempt(sample=1, attempt=1, errors=None):
    """Represent a complete pure-numeric reply with its unchanged validator evidence."""
    return {"sample": sample, "attempt": attempt, "status": "completed", "response_status": "completed",
            "validation": {"valid": False, "expected_count": 327, "count": 326, "lower": 1, "upper": 355,
                           "minimum": 1, "maximum": 355, "out_of_range_count": 0,
                           "errors": errors or ["count_mismatch"]}}


class AssessmentChecks(unittest.TestCase):
    """Keep model mismatch, ambiguous labels and unsuccessful requests distinguishable."""

    def setUp(self):
        self.job = {"id": "offline-result", "kind": "fingerprint", "status": "completed", "model": "gpt-6.1-sol"}

    def test_routing_to_luna_and_exact_match_have_opposite_scores(self):
        mismatch = assess_fingerprint(self.job, scored(("gpt-5.6-luna", .999), ("gpt-6.1-sol", .001)))
        self.assertEqual((mismatch["code"], mismatch["score"]), ("mismatch", 99.9))
        match = assess_fingerprint(self.job, scored(("gpt-6.1-sol", .999), ("gpt-5.6-luna", .001)))
        self.assertEqual((match["code"], match["score"]), ("match", .1))

    def test_expected_model_is_the_selected_request_model(self):
        job = {**self.job, "configured_model": "gpt-6.1-sol", "model": "gpt-5.6-luna", "model_source": "override"}
        result = assess_fingerprint(job, scored(("gpt-5.6-luna", .999), ("gpt-6.1-sol", .001)))
        self.assertEqual((result["code"], result["score"]), ("match", .1))

    def test_merged_reference_label_cannot_prove_the_configured_model(self):
        analysis = scored(("gpt-6-astra/6.1-sol", .999), ("gpt-5.6-luna", .001))
        analysis["results"][0]["model"] = "gpt-6-astra"
        original = deepcopy(analysis)
        result = assess_fingerprint(self.job, analysis)
        self.assertEqual(result["code"], "grouped")
        self.assertIsNone(result["score"])
        self.assertEqual(result["prediction_name"], "gpt-6-astra/6.1-sol")
        self.assertEqual(analysis, original)

    def test_low_candidate_concentration_keeps_a_score_but_requires_review(self):
        result = assess_fingerprint(self.job, scored(("gpt-5.6-luna", .6), ("gpt-6.1-sol", .05), ("gpt-6-sol", .35)))
        self.assertEqual((result["code"], result["score"]), ("review", 95))

    def test_overlapping_expected_labels_are_summed(self):
        result = assess_fingerprint(self.job, scored(("gpt-6.1-sol", .7), ("gpt-6-astra/6.1-sol", .25), ("gpt-5.6-luna", .05)))
        self.assertEqual((result["code"], result["score"]), ("review", 5))

    def test_unknown_alias_and_missing_full_evidence_are_not_scored(self):
        analysis = scored(("gpt-5.6-luna", .999), ("gpt-6.1-sol", .001))
        for job, evidence in (({**self.job, "model": "gpt-6.1-sol-latest"}, analysis),
                              (self.job, {"prediction_name": "gpt-5.6-luna", "probability": 1}),
                              (self.job, {**analysis, "used_outputs": 2}),
                              (self.job, {**analysis, "decision": "unscored"})):
            with self.subTest(job=job, evidence=evidence):
                result = assess_fingerprint(job, evidence)
                self.assertEqual(result["code"], "review")
                self.assertIsNone(result["score"])

    def test_invalid_and_incomplete_probability_mass_is_not_scored(self):
        for value in (True, math.nan, math.inf, -.1, 1.01, None, .4):
            with self.subTest(value=value):
                result = assess_fingerprint(self.job, scored(("gpt-5.6-luna", value), ("gpt-6.1-sol", .001)))
                self.assertEqual(result["code"], "review")
                self.assertIsNone(result["score"])

    def test_failure_and_pending_requests_never_get_a_mismatch_score(self):
        for status, expected in (("failed", "error"), ("cancelled", "error"), ("running", "running"), ("queued", "running")):
            result = assess_fingerprint({**self.job, "status": status}, scored(("gpt-5.6-luna", 1)))
            self.assertEqual(result["code"], expected)
            self.assertIsNone(result["score"])

    def test_visible_rounding_and_thresholds_are_consistent(self):
        result = assess_fingerprint(self.job, scored(("gpt-5.6-luna", .8996), ("gpt-6.1-sol", .1004)))
        self.assertEqual((result["code"], result["score"]), ("mismatch", 90))
        result = assess_fingerprint(self.job, scored(("gpt-5.6-luna", .8994), ("gpt-6.1-sol", .1006)))
        self.assertEqual((result["code"], result["score"]), ("review", 89.9))

    def test_two_complete_numeric_failures_on_the_same_question_are_a_strong_signal(self):
        attempts = [invalid_attempt(attempt=1), invalid_attempt(attempt=2)]
        result = assess_fingerprint({**self.job, "status": "failed", "attempts": attempts})
        self.assertEqual((result["code"], result["score"], result["adherence_score"]), ("sample_anomaly", 90, 90))
        self.assertIsNone(result["model_mismatch_score"])
        self.assertEqual(result["sample_anomaly_count"], 2)
        self.assertEqual((result["sample_evidence"][0]["expected_count"], result["sample_evidence"][0]["parsed_count"]), (327, 326))

    def test_repeated_range_errors_show_actual_bounds_without_claiming_a_model(self):
        attempts = [invalid_attempt(attempt=number, errors=["out_of_range"]) for number in (1, 2)]
        for attempt in attempts:
            attempt["validation"].update(count=327, maximum=357, out_of_range_count=1)
        result = assess_fingerprint({**self.job, "status": "failed", "attempts": attempts})
        self.assertEqual((result["code"], result["score"]), ("sample_anomaly", 90))
        self.assertEqual((result["sample_evidence"][0]["upper"], result["sample_evidence"][0]["maximum"]), (355, 357))
        self.assertIsNone(result["prediction_name"])

    def test_two_different_questions_or_duplicate_attempts_are_not_a_same_question_retry(self):
        for attempts in ([invalid_attempt(sample=1), invalid_attempt(sample=2)],
                         [invalid_attempt(), invalid_attempt()]):
            result = assess_fingerprint({**self.job, "status": "failed", "attempts": attempts})
            self.assertEqual((result["code"], result["score"]), ("review", 60))

    def test_a_recovered_invalid_reply_remains_visible_beside_merged_reference_ambiguity(self):
        analysis = scored(("gpt-6-astra/6.1-sol", .999), ("gpt-5.6-luna", .001))
        result = assess_fingerprint({**self.job, "attempts": [invalid_attempt()]}, analysis)
        self.assertEqual((result["code"], result["score"]), ("review", 60))
        self.assertIsNone(result["model_mismatch_score"])
        self.assertIn("无法区分", result["reason"])

    def test_refusals_with_numbers_are_not_counted_as_strong_pure_numeric_evidence(self):
        attempts = [invalid_attempt(attempt=number, errors=["ambiguous_format", "count_mismatch"]) for number in (1, 2)]
        result = assess_fingerprint({**self.job, "status": "failed", "attempts": attempts})
        self.assertEqual((result["code"], result["score"]), ("review", 60))

    def test_incomplete_truncated_or_network_replies_never_count_as_adherence_failures(self):
        for fields in ({"status": "failed"}, {"response_status": "incomplete"}, {"partial_reply": True},
                       {"truncated": True}, {"finish_reason": "length"}):
            attempts = [{**invalid_attempt(attempt=number), **fields} for number in (1, 2)]
            result = assess_fingerprint({**self.job, "status": "failed", "attempts": attempts})
            self.assertEqual(result["code"], "error")
            self.assertIsNone(result["score"])
            self.assertEqual(result["sample_anomaly_count"], 0)

    def test_risk_uses_the_larger_evidence_score_without_hiding_model_mismatch(self):
        attempts = [invalid_attempt(attempt=number) for number in (1, 2)]
        result = assess_fingerprint({**self.job, "attempts": attempts}, scored(("gpt-5.6-luna", .999), ("gpt-6.1-sol", .001)))
        self.assertEqual((result["code"], result["score"], result["model_mismatch_score"]), ("mismatch", 99.9, 99.9))
        self.assertEqual(result["adherence_score"], 90)


if __name__ == "__main__":
    unittest.main()
