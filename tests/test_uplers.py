"""Uplers feed query + record shaping — no network."""
import unittest

from src.sites.uplers import (
    apply_url_of, board_url, exp_band, feed_query, feed_rows, html_plain, job_from_record, skill_names, years_max, years_min,
)

RECORD = {
    "id": 179966,
    "HR_Number": "HR161225171418",
    "RequestForTalent": "Backend Engineer",
    "HR_Role": "Backend Engineer",
    "CompanyName": "NeuronERP",
    "YearOfExp": "2.00",
    "max_yoe": "5.00",
    "ModeOfWork": "Remote",
    "cost_string": "Confidential",
    "HowSoon": "30 Days",
    "joining_period": "30 Days",
    "Availability": "Full Time",
    "job_nature": "Uplers On-Boarded",
    "is_applied": False,
    "is_aggregator_job": False,
    "JobDescription": "<p>Strong proficiency in <strong>Python</strong> and FastAPI.</p>",
    "skills": [
        {"skill": {"name": "Python", "type": "must_have"}},
        {"skill": {"name": "FastAPI", "type": "must_have"}},
        {"skill": {"name": "AI Agent", "type": "good_to_have"}},
    ],
    "job_location": [{"city_name": "Bengaluru", "state_name": "Karnataka"}],
    "company": {"company_name": "NeuronERP", "linkedin_url": "https://www.linkedin.com/company/neuron-erp-solutions/"},
    "detail": {"apply_url": None, "aggregator_application_link": None},
}


class ExpBandTests(unittest.TestCase):
    def test_two_years_is_the_two_to_four_band(self):
        self.assertEqual(exp_band(2), "2,4")

    def test_zero_and_senior_clamp_to_known_bands(self):
        self.assertEqual(exp_band(0), "0,2")
        self.assertEqual(exp_band(14), "12,14")
        self.assertEqual(exp_band(99), "12,14")


class FeedQueryTests(unittest.TestCase):
    def test_matches_captured_experience_filter(self):
        """Live All Jobs call with Experience 2–4 and nothing else checked."""
        q = feed_query(1, {"experience": "2,4"})
        self.assertEqual(q, "?pagination=10&page=1&is_count=0&experience=2%2C4&partner_companies=1")

    def test_matches_the_spa_query_string(self):
        q = feed_query(1, {"search": "java", "experience": "2,4", "modes": ["remote"]})
        self.assertTrue(q.startswith("?pagination=10&page=1&is_count=0"))
        self.assertIn("search=java", q)
        self.assertIn("experience=2%2C4", q)
        self.assertIn("engagements=%5B%7B%22type%22%3A%22Remote%22%7D%5D", q)
        self.assertTrue(q.endswith("&partner_companies=1"))

    def test_saved_feed_drops_other_filters(self):
        q = feed_query(2, {"saved": True, "search": "go", "experience": "2,4"})
        self.assertIn("is_saved_filter=1", q)
        self.assertIn("search=go", q)
        self.assertNotIn("experience=", q)

    def test_count_flag(self):
        q = feed_query(1, {"experience": "2,4"}, count=True)
        self.assertIn("is_count=1", q)
        self.assertNotIn("activeJob=", q)

    def test_board_referer_matches_the_site(self):
        url = board_url({"experience": "2,4", "active_job": "HR010926123251"})
        self.assertEqual(
            url,
            "https://platform.uplers.com/talent/all-opportunities?activeJob=HR010926123251&experience=2%2C4")


class RecordTests(unittest.TestCase):
    def test_job_card_uses_end_client_and_must_haves(self):
        job = job_from_record(RECORD)
        self.assertIsNotNone(job)
        self.assertEqual(job.id, "HR161225171418")
        self.assertEqual(job.title, "Backend Engineer")
        self.assertEqual(job.company, "NeuronERP")
        self.assertIn("Remote", job.location)
        self.assertIn("Bengaluru", job.location)
        self.assertEqual(job.tags, ["Python", "FastAPI"])
        self.assertEqual(job.salary, "")
        self.assertIn("activeJob=HR161225171418", job.url)

    def test_skills_split_and_html_stripped(self):
        self.assertEqual(skill_names(RECORD, "must_have"), ["Python", "FastAPI"])
        self.assertEqual(html_plain(RECORD["JobDescription"]), "Strong proficiency in Python and FastAPI.")

    def test_zero_max_yoe_is_unbounded(self):
        self.assertEqual(years_min(RECORD), 2.0)
        self.assertEqual(years_max(RECORD), 5.0)
        self.assertIsNone(years_max({"max_yoe": "0.00"}))

    def test_external_apply_url_ignores_uplers_links(self):
        self.assertEqual(apply_url_of(RECORD), "")
        rec = dict(RECORD, detail={"apply_url": "https://jobs.example.com/role"})
        self.assertEqual(apply_url_of(rec), "https://jobs.example.com/role")
        rec = dict(RECORD, detail={"apply_url": "https://platform.uplers.com/talent/all-opportunities/HR1"})
        self.assertEqual(apply_url_of(rec), "")

    def test_feed_rows_read_hrs_data(self):
        rows = feed_rows({"hrs": {"data": [RECORD], "current_page": 1, "last_page": 3}})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], 179966)


if __name__ == "__main__":
    unittest.main()
