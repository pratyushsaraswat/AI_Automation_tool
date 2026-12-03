"""Question shape must decide the answer. A years-count, a Yes/No, and a URL are not interchangeable."""
import unittest
from pathlib import Path

import yaml

from src.core.answer_engine import AnswerEngine
from src.core.models import Field, Job, JobDetail

ROOT = Path(__file__).resolve().parents[1]
PROFILE = yaml.safe_load((ROOT / "config" / "profile.yaml").read_text())


def engine(resume: str = "") -> AnswerEngine:
    eng = AnswerEngine(PROFILE, resume, None)
    eng.memory.entries = []          # don't read or write data/answer_memory.json
    return eng


def field(label: str, kind: str = "text", options: list[str] | None = None) -> Field:
    return Field(label, kind, options or [], required=True)


def answer(label: str, kind: str = "text", options: list[str] | None = None, resume: str = ""):
    detail = JobDetail(Job("naukri", "1", "Java Full Stack Developer", "Cotiviti", "https://example"), "")
    return engine(resume).resolve(field(label, kind, options), detail, use_llm=False)


class AnswerShapeTests(unittest.TestCase):
    def test_years_with_known_skills_stay_a_number(self):
        got = answer("How many years of hands-on experience do you have with Java and Spring Boot?")
        self.assertIsNotNone(got)
        self.assertEqual(got.value, "2")

    def test_which_framework_names_the_one_on_the_profile(self):
        got = answer("Which frontend framework have you worked on hands-on: Angular or React? How many years?")
        self.assertIsNotNone(got)
        self.assertEqual(got.value, "React, 2 years")

    def test_resume_skill_is_named_with_the_profile_skill(self):
        resume = "SKILLS Frontend: Angular, React.js, TypeScript"
        got = answer(
            "Which frontend framework have you worked on hands-on: Angular or React? How many years?",
            resume=resume,
        )
        self.assertIsNotNone(got)
        self.assertEqual(got.value, "Angular and React, 2 years")

    def test_which_framework_picks_the_react_option(self):
        got = answer(
            "Which frontend framework have you worked on hands-on: Angular or React? How many years?",
            kind="radio", options=["Angular", "React"],
        )
        self.assertIsNotNone(got)
        self.assertEqual(got.value, "React")

    def test_yes_no_experience_is_not_a_year_count(self):
        got = answer("Do you have hands-on experience with SQL and/or NoSQL databases?")
        self.assertIsNotNone(got)
        self.assertEqual(got.value, "Yes")

    def test_yes_no_uses_the_yes_option(self):
        got = answer(
            "Do you have hands-on experience with SQL and/or NoSQL databases?",
            kind="radio", options=["Yes", "No"],
        )
        self.assertEqual(got.value, "Yes")

    def test_missing_skill_on_an_and_question_is_not_invented(self):
        got = answer("How many years of hands-on experience do you have with Java and COBOL?")
        self.assertIsNone(got)

    def test_github_copilot_is_not_the_github_url(self):
        got = answer(
            "Have you used AI coding tools such as GitHub Copilot, Claude Code, or Cursor as part of development?"
        )
        self.assertIsNone(got)

    def test_github_url_still_fills_a_github_field(self):
        for label in ("GitHub URL", "Please share your GitHub profile link", "What is your GitHub?"):
            got = answer(label)
            self.assertIsNotNone(got, label)
            self.assertEqual(got.value, "https://github.com/pratyushsaraswat", label)

    def test_experience_with_github_copilot_is_not_a_url(self):
        got = answer("Experience with GitHub Copilot")
        self.assertTrue(got is None or not str(got.value).startswith("http"))

    def test_relocate_still_yes(self):
        got = answer("Are you willing to relocate?")
        self.assertIsNotNone(got)
        self.assertEqual(got.value, "Yes")

    def test_specific_city_office_is_not_assumed(self):
        got = answer("Are you open to working from the Hyderabad office 2-3 days a week?")
        self.assertIsNone(got)

    def test_golang_synonym_counts_as_go(self):
        got = answer("How many years of experience do you have with Golang?")
        self.assertIsNotNone(got)
        self.assertEqual(got.value, "2")


if __name__ == "__main__":
    unittest.main()
