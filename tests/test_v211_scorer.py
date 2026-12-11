"""v2.1.1 regression tests, gaps 1 and 3: scorer OR-groups / ambiguous terms and requirement extraction (offline, synthetic text)."""
import unittest

from joblens import scorer


# ---------------------------------------------------------------- gap 3: scorer
PROFILE = {"skills": ["python", "sql"], "tools": ["docker"], "domains": ["data engineering"], "years_experience": 3}


def one(text, profile=PROFILE, kind="required"):
    return scorer.score_requirement({"text": text, "kind": kind}, profile)


class ScorerTests(unittest.TestCase):
    def test_or_group_any_option_matches(self):
        r = one("Experience in one or more general purpose languages: Python, Golang, Rust, Java, JavaScript, etc.")
        self.assertEqual(r["status"], scorer.MATCHED)
        self.assertEqual(r["missing_terms"], [])

    def test_inline_or_group(self):
        self.assertEqual(one("Proficiency in Python or Go or Rust")["status"], scorer.MATCHED)
        self.assertEqual(one("Proficiency in Java or Rust or Scala")["status"], scorer.MISSING)

    def test_and_list_still_needs_all(self):
        r = one("Experience with Python and Kubernetes and Terraform")
        self.assertNotEqual(r["status"], scorer.MATCHED)
        self.assertIn("kubernetes", r["missing_terms"])

    def test_n_of_group(self):
        r = one("Experience with 2 or more of: Python, SQL, Kubernetes, Kafka")
        self.assertEqual(r["status"], scorer.MATCHED)
        r = one("Experience with 3 or more of: Python, Kubernetes, Kafka, Spark")
        self.assertNotEqual(r["status"], scorer.MATCHED)

    def test_go_the_verb_is_not_the_language(self):
        prof = {"skills": ["go", "python"]}
        self.assertEqual(scorer._req_terms("You should go above and beyond for customers", {"go"}), [])
        self.assertEqual(scorer._req_terms("Ready to go from idea to launch", {"go"}), [])
        self.assertIn("go", scorer._req_terms("Experience with Golang services", {"go"}))
        self.assertIn("go", scorer._req_terms("Proficiency in Python, Go, or Rust", {"go"}))
        self.assertEqual(one("Should go the extra mile", prof)["matched_terms"], [])

    def test_rest_word_vs_rest_api(self):
        self.assertEqual(scorer._req_terms("Rest of the team is remote", {"rest"}), [])
        self.assertIn("rest", scorer._req_terms("Build REST APIs", {"rest"}))

    def test_generic_words_do_not_inflate_matches(self):
        prof = {"skills": ["python"], "domains": ["engineering", "analytics"]}
        r = one("Fluent with AI coding tools as part of your day-to-day engineering practice.", prof)
        self.assertEqual(r["status"], scorer.MISSING)
        self.assertEqual(r["matched_terms"], [])
        r = one("Experience in marketing technology, growth or analytics.", prof)
        self.assertEqual(r["status"], scorer.MISSING)

    def test_generic_terms_overridable(self):
        prof = {"skills": ["analytics"], "generic_terms": []}
        self.assertEqual(one("Strong analytics background", prof)["status"], scorer.MATCHED)

    def test_specific_phrases_still_match(self):
        self.assertEqual(one("Hands-on data engineering experience")["status"], scorer.MATCHED)


# ---------------------------------------------------------------- gap 1: extraction
POSTING = """Senior Data Engineer

About the role
We are a fast-growing company building great products. Our team loves data.

What you'll do
- Build pipelines that serve millions of users
- Own the roadmap for the data platform

Qualifications
- 5+ years of experience building data pipelines
- Strong SQL and Python skills
- Excellent communication skills

Nice to have
- Experience with Docker

Compensation
The pay range for this role is $150,000 - $200,000 per year. Final offer amounts are determined by multiple factors.

Benefits
- Health, dental and vision

Apply for this job
* indicates a required field
First Name *
Voluntary Self-Identification
Gender
Are you a veteran?
"""


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        self.reqs = scorer.extract_requirements(POSTING)
        self.texts = [r["text"] for r in self.reqs]

    def test_recall_real_requirements_kept(self):
        for needle in ("5+ years of experience", "Strong SQL and Python", "Excellent communication", "Experience with Docker"):
            self.assertTrue(any(needle in t for t in self.texts), needle)

    def test_noise_excluded(self):
        joined = " ".join(self.texts).lower()
        for bad in ("pay range", "final offer", "indicates a required field", "veteran", "gender", "benefits", "health, dental",
                    "roadmap", "build pipelines", "fast-growing", "voluntary"):
            self.assertNotIn(bad, joined)

    def test_kinds(self):
        kinds = {r["text"]: r["kind"] for r in self.reqs}
        self.assertEqual(kinds["Experience with Docker"], "preferred")
        self.assertEqual(kinds["Strong SQL and Python skills"], "required")

    def test_arbitration_and_eeo_lines_dropped(self):
        text = "Requirements:\n- 3 years of Python\n- I understand and agree to binding arbitration, written demand required\n" \
               "- Equal opportunity employer statement\n"
        out = [r["text"] for r in scorer.extract_requirements(text)]
        self.assertEqual(out, ["3 years of Python"])

    def test_apply_button_above_the_body_does_not_hide_requirements(self):
        text = "Title\nCity, ST\nApply for this job\nIntro paragraph.\n## Qualifications\n- 4 years of SQL\n- Python\n## Bonus Qualifications\n- Docker\n"
        out = {r["text"]: r["kind"] for r in scorer.extract_requirements(text)}
        self.assertEqual(out, {"4 years of SQL": "required", "Python": "required", "Docker": "preferred"})

    def test_beneficial_but_not_necessary_is_preferred(self):
        text = "Requirements\n- Python\n- Active clearance is beneficial but not necessary\n"
        kinds = {r["text"]: r["kind"] for r in scorer.extract_requirements(text)}
        self.assertEqual(kinds["Active clearance is beneficial but not necessary"], "preferred")

    def test_bullet_marker_on_its_own_line(self):
        text = "Requisite skills:\n-\nExperience with the Linux kernel\n-\nFamiliarity with constructing eBPF programs.\n"
        out = [r["text"] for r in scorer.extract_requirements(text)]
        self.assertEqual(out, ["Experience with the Linux kernel", "Familiarity with constructing eBPF programs."])

    def test_trailing_must_line_after_bullets_is_kept(self):
        text = "Qualifications\n- Python\n- SQL\nMust be planning on graduating in 2027.\nOffer Deadline\nThe deadline is soon.\n"
        out = [r["text"] for r in scorer.extract_requirements(text)]
        self.assertEqual(out, ["Python", "SQL", "Must be planning on graduating in 2027."])

    def test_alternate_headings(self):
        text = "Who you might be\n- You know Python well\n\nWhat you should have\n- SQL fluency\n\nIn this role you will\n- Ship things\n"
        out = [r["text"] for r in scorer.extract_requirements(text)]
        self.assertEqual(out, ["You know Python well", "SQL fluency"])

    def test_preferably_marks_preferred(self):
        text = "Requirements\n- Python\n- Preferably Rust experience\n"
        kinds = {r["text"]: r["kind"] for r in scorer.extract_requirements(text)}
        self.assertEqual(kinds["Preferably Rust experience"], "preferred")

    def test_fallback_for_unstructured_text_still_finds_requirements(self):
        text = "Join us. We need someone with 3 years of experience in Python. Must know SQL. Free lunch on Fridays."
        out = " ".join(r["text"] for r in scorer.extract_requirements(text))
        self.assertIn("Python", out)
        self.assertNotIn("lunch", out)


if __name__ == "__main__":
    unittest.main()
