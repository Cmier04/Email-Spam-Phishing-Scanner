"""Variants must be about the email being studied; local-AI replies must be parsed leniently."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from app.models.schemas import WhatIfTransformationRequest
from app.services.email_theme import describe_email, detect_theme
from app.services.learning_lab_service import run_what_if_experiment
from app.services.local_ai_summary_service import (
    LocalAIInvalid,
    _build_prompt_data,
    _validate_generated_text,
    extract_json_object,
)
from app.models.schemas import LearningSummary

SUBJECT = "MAKE $5,000 EVERY WEEK FROM HOME!!!"
BODY = (
    "TIRED OF WORKING FOR SOMEONE ELSE?\n\nEarn thousands of dollars every week with "
    "absolutely NO EXPERIENCE REQUIRED!\n\n100% guaranteed income.\nNo qualifications.\n"
    "EXCLUSIVE LIMITED TIME OFFER!!!\nFinancial Freedom Marketing Group"
)
GOOD = json.dumps({
    "explanation": "This income offer relies on guaranteed-result claims, so the calmer wording is easier to judge.",
    "practical_tip": "Check any earning offer independently before replying to it.",
})


def _experiment(transformation_id: str, part: str):
    email = {"id": "demo-x", "sender": "HMW <a@example.com>", "subject": SUBJECT, "body": BODY}
    with patch("app.services.learning_lab_service.is_demo_email_id", return_value=True), patch(
        "app.services.learning_lab_service.get_demo_experiment_email", return_value=email
    ):
        return run_what_if_experiment(
            "demo-x", [WhatIfTransformationRequest(part=part, transformation_id=transformation_id)],
            include_summary=False,
        )


class ThemeTests(unittest.TestCase):
    def test_income_spam_is_recognised_with_cues(self):
        info = describe_email({"subject": SUBJECT, "body": BODY})
        self.assertEqual(info["email_theme"], "a work-from-home or income offer")
        cues = info["warning_signs_present"]
        self.assertIn("heavy use of ALL-CAPS wording", cues)
        self.assertIn("guaranteed-result claims", cues)
        self.assertIn("repeated exclamation marks", cues)

    def test_account_emails_keep_the_original_wording(self):
        self.assertEqual(detect_theme("Verify your account", "Please verify now.").key, "account")

    def test_fixed_variants_follow_the_email_topic(self):
        self.assertEqual(_experiment("subject-urgent", "subject").modified_subject,
                         "Action requested today: earning opportunity")
        self.assertEqual(_experiment("subject-informative", "subject").modified_subject,
                         "Earning opportunity information for your records")
        self.assertEqual(_experiment("subject-wording", "subject").modified_subject,
                         "A note about an earning opportunity")
        self.assertIn("earning opportunity", _experiment("body-pressure", "body").modified_body)
        self.assertNotIn("account", _experiment("body-reassuring", "body").modified_body)

    def test_summary_prompt_carries_theme_but_no_email_text(self):
        facts = _build_prompt_data(
            LearningSummary(source="dynamic", changes_made=["x"], why_it_mattered="y", what_you_should_learn="z"),
            describe_email({"subject": SUBJECT, "body": BODY}),
        )
        self.assertEqual(facts["email_theme"], "a work-from-home or income offer")
        self.assertNotIn("NO EXPERIENCE REQUIRED", json.dumps(facts))


class LenientParsingTests(unittest.TestCase):
    def test_fenced_and_think_wrapped_json_is_accepted(self):
        for wrapped in ("```json\n%s\n```" % GOOD, "<think>\n\n</think>\n" + GOOD, "Sure! " + GOOD):
            self.assertEqual(len(_validate_generated_text(wrapped)), 2)

    def test_truncated_json_is_still_rejected(self):
        with self.assertRaises(LocalAIInvalid):
            extract_json_object(GOOD[:60])

    def test_over_long_field_is_trimmed_not_rejected(self):
        long = json.dumps({"explanation": "This is a calm sentence about the offer. " * 30,
                           "practical_tip": "Verify unexpected offers through a trusted source."})
        explanation, _ = _validate_generated_text(long)
        self.assertLessEqual(len(explanation), 450)

    def test_one_bad_sentence_is_dropped_but_the_rest_survives(self):
        mixed = json.dumps({"explanation": "This is definitely a scam. The offer leans on guaranteed-result claims.",
                            "practical_tip": "Verify unexpected offers through a trusted source."})
        explanation, _ = _validate_generated_text(mixed)
        self.assertNotIn("definitely", explanation)
        self.assertIn("guaranteed-result", explanation)


def _run(subject, body, transformation_id, part):
    email = {"id": "d", "sender": "A <a@example.com>", "subject": subject, "body": body}
    with patch("app.services.learning_lab_service.is_demo_email_id", return_value=True), patch(
        "app.services.learning_lab_service.get_demo_experiment_email", return_value=email
    ):
        return run_what_if_experiment(
            "d", [WhatIfTransformationRequest(part=part, transformation_id=transformation_id)],
            include_summary=False,
        )


class AnyEmailTests(unittest.TestCase):
    def test_request_edit_applies_with_zero_one_or_many_requests(self):
        for body in (
            "Spring planting tips for your garden.",                                  # none
            "Please confirm your card. Please verify now. Click here to pay.",        # several
            "Hello,\nPlease reply with your toppings.",                              # one
        ):
            result = _run("Hello", body, "request-rephrase", "request")
            self.assertTrue(result.applied_transformations[0].applied, body)

    def test_first_request_is_replaced_and_others_kept(self):
        result = _run("Hi", "Intro line. Please send it. Please also pay.", "request-pressure", "request")
        self.assertNotIn("Please send it", result.modified_body)
        self.assertIn("Please also pay", result.modified_body)

    def test_no_request_means_advice_is_appended_not_an_error(self):
        result = _run("News", "Spring planting tips.", "request-independent", "request")
        self.assertTrue(result.modified_body.startswith("Spring planting tips."))
        self.assertIn("contact the service", result.modified_body)

    def test_empty_body_still_rewrites_and_does_not_mention_accounts(self):
        result = _run("Weekly digest", "", "body-rephrase", "body")
        self.assertTrue(result.applied_transformations[0].applied)
        self.assertNotIn("account", result.modified_body.lower())

    def test_non_account_request_fallback_does_not_mention_accounts(self):
        result = _run("News", "Spring tips. Please read.", "request-rephrase", "request")
        self.assertNotIn("account", result.modified_body.lower())


if __name__ == "__main__":
    unittest.main()
