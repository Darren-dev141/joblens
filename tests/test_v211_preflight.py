"""v2.1.1 regression tests, gap 2: pre-flight clearance wording and years patterns (offline, synthetic text)."""
import unittest

from joblens import preflight


# ---------------------------------------------------------------- gap 2: pre-flight
def checks(text, **policy):
    pad = "\nWe are hiring for an engineering role on a remote-friendly team. Work remotely from anywhere in the US."
    res = preflight.evaluate("https://boards.example.test/j/9", text + pad, policy={**preflight.load_policy(), **policy})
    return res, {c["rule"]: c for c in res["reasons"]}


class ClearanceTests(unittest.TestCase):
    OPTIONAL = ("Security clearance is beneficial but not necessary. Python and SQL experience helpful.",
                "An active clearance is preferred.", "A security clearance is a plus.",
                "Security clearance nice to have.", "Clearance is not required for this role.",
                "Eligibility for a security clearance is optional.")

    def test_optional_wording_is_not_a_hard_stop(self):
        for text in self.OPTIONAL:
            with self.subTest(text=text):
                res, c = checks(text)
                self.assertNotEqual(c.get("clearance", {}).get("severity"), preflight.HARD_STOP)
                self.assertNotEqual(res["verdict"], preflight.HARD_STOP)

    def test_optional_wording_still_recorded_as_info(self):
        _, c = checks(self.OPTIONAL[0])
        self.assertIn("clearance_optional", c)

    def test_clearance_under_a_preferred_heading_is_optional(self):
        text = "## What We Value\n- Active US security clearance, or willingness to obtain one.\n## What We Require\n- Python"
        res, c = checks(text)
        self.assertNotEqual(res["verdict"], preflight.HARD_STOP)
        self.assertIn("clearance_optional", c)

    def test_clearance_under_a_requirements_heading_still_stops(self):
        text = "## What We Value\n- Curiosity\n## What We Require\n- Active US security clearance"
        res, _ = checks(text)
        self.assertEqual(res["verdict"], preflight.HARD_STOP)

    def test_required_clearance_still_hard_stops(self):
        for text in ("Active TS/SCI security clearance required.", "Must hold a Secret security clearance.",
                     "Candidates must be able to obtain a security clearance."):
            with self.subTest(text=text):
                res, c = checks(text)
                self.assertEqual(res["verdict"], preflight.HARD_STOP, text)

    def test_required_in_one_sentence_beats_optional_in_another(self):
        res, _ = checks("TS/SCI clearance required.\nA second language is a plus; clearance not needed for relocation support.")
        self.assertEqual(res["verdict"], preflight.HARD_STOP)


class YearsTests(unittest.TestCase):
    def yrs(self, text):
        return preflight.min_years_required(text)[0]

    def test_years_without_the_word_experience(self):
        self.assertEqual(self.yrs("6+ years in combined hardware and software verification"), 6)
        self.assertEqual(self.yrs("4 years of Python"), 4)
        self.assertEqual(self.yrs("3+ years working with distributed systems"), 3)

    def test_existing_experience_forms_still_work(self):
        self.assertEqual(self.yrs("5+ years of professional experience"), 5)
        self.assertEqual(self.yrs("at least 7 years experience building data pipelines"), 7)
        self.assertEqual(self.yrs("3-5 years of relevant experience"), 3)
        self.assertEqual(self.yrs("6-8+ years of proven experience in sales"), 6)

    def test_company_age_and_ages_are_not_requirements(self):
        for text in ("We have 10+ years in business and 200 employees.", "With 25 years of history we are growing.",
                     "Founded 15 years ago.", "Candidates must be 18 years of age or older.",
                     "For over 20 years we have served customers."):
            with self.subTest(text=text):
                self.assertIsNone(self.yrs(text))

    def test_preferred_years_ignored(self):
        self.assertIsNone(self.yrs("10+ years of experience is a plus but not required"))

    def test_optional_wording_on_a_neighbouring_bullet_does_not_hide_a_required_years(self):
        text = "- Security clearance is beneficial but not necessary\n## What We Require\n- 6+ years experience in designing features"
        self.assertEqual(self.yrs(text), 6)

    def test_years_under_a_preferred_heading_are_ignored(self):
        self.assertIsNone(self.yrs("Nice to have:\n- 10+ years of experience with Kafka"))
        self.assertEqual(self.yrs("Nice to have:\n- Kafka\n## Requirements\n- 7+ years of experience"), 7)

    def test_hard_stop_when_over_cap(self):
        res, c = checks("Requirements:\n- 12+ years in distributed systems")
        self.assertEqual(c["min_years_experience"]["severity"], preflight.HARD_STOP)

    def test_company_age_does_not_trigger_cap(self):
        res, c = checks("We have 15+ years in business.\nRequirements:\n- 2 years of Python")
        self.assertNotEqual(c.get("min_years_experience", {}).get("severity"), preflight.HARD_STOP)


if __name__ == "__main__":
    unittest.main()
