import json
import os
import tempfile
import unittest

from joblens import scorer as S

PROFILE = {"skills": ["Python", "SQL", "Data Analysis"], "tools": ["Docker", "Postgres", "Git"],
           "domains": ["healthcare"], "years_experience": 3, "years": {"python": 4}}

POSTING = """Data Engineer

## Responsibilities
- Build pipelines and dashboards

## Requirements
- Proficiency in Python and SQL
- Experience with Kubernetes and Terraform
- 3+ years of experience with Docker
- Strong communication skills

## Nice to have
- Experience with Airflow
- Familiarity with PostgreSQL
"""


class ExtractTests(unittest.TestCase):
    def test_sections_and_kinds(self):
        reqs = S.extract_requirements(POSTING)
        kinds = [(r["text"][:20], r["kind"]) for r in reqs]
        self.assertEqual(len(reqs), 6)  # responsibilities bullet excluded
        self.assertEqual([r["kind"] for r in reqs], ["required"] * 4 + ["preferred"] * 2)
        self.assertNotIn("Build pipelines", " ".join(r["text"] for r in reqs), kinds)

    def test_fallback_for_unstructured_text(self):
        reqs = S.extract_requirements("We love dogs. You must know Python and have experience with SQL databases.")
        self.assertEqual(len(reqs), 1)
        self.assertIn("Python", reqs[0]["text"])

    def test_empty(self):
        self.assertEqual(S.extract_requirements(""), [])


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.r = S.score_posting(POSTING, PROFILE)

    def row(self, needle):
        return [x for x in self.r["requirements"] if needle in x["text"]][0]

    def test_per_requirement_statuses(self):
        self.assertEqual(self.row("Proficiency in Python")["status"], S.MATCHED)
        self.assertEqual(self.row("Kubernetes")["status"], S.MISSING)
        self.assertEqual(self.row("3+ years")["status"], S.MATCHED)      # Docker, 3 yrs overall >= 3
        self.assertEqual(self.row("Airflow")["status"], S.MISSING)
        self.assertEqual(self.row("PostgreSQL")["status"], S.MATCHED)    # alias postgres == postgresql

    def test_missing_terms_are_reported(self):
        self.assertEqual(sorted(self.row("Kubernetes")["missing_terms"]), ["kubernetes", "terraform"])

    def test_score_is_transparent_weighted_average(self):
        # required: matched, missing, matched, (communication: no vocab, word overlap -> missing) ; preferred: missing, matched
        rows = self.r["requirements"]
        num = sum(S.WEIGHT[x["kind"]] * S.VALUE[x["status"]] for x in rows)
        den = sum(S.WEIGHT[x["kind"]] for x in rows)
        self.assertAlmostEqual(self.r["score"], round(100 * num / den, 1))
        self.assertEqual(sum(self.r["counts"].values()), len(rows))

    def test_gaps_only_list_required_shortfalls(self):
        self.assertTrue(any("Kubernetes" in g for g in self.r["gaps"]))
        self.assertFalse(any("Airflow" in g for g in self.r["gaps"]))

    def test_years_shortfall_downgrades(self):
        req = {"text": "7+ years of experience with Python", "kind": "required"}
        short = S.score_requirement(req, {"skills": ["python"], "years": {"python": 4}})
        self.assertEqual((short["status"], short["years_required"], short["years_have"]), (S.PARTIAL, 7, 4))
        far = S.score_requirement(req, {"skills": ["python"], "years": {"python": 1}})
        self.assertEqual(far["status"], S.MISSING)
        ok = S.score_requirement(req, {"skills": ["python"], "years": {"python": 9}})
        self.assertEqual(ok["status"], S.MATCHED)

    def test_partial_when_half_of_terms_match(self):
        r = S.score_requirement({"text": "Python and Kubernetes", "kind": "required"}, {"skills": ["python"]})
        self.assertEqual(r["status"], S.PARTIAL)

    def test_empty_profile_scores_zero_not_crash(self):
        r = S.score_posting(POSTING, {})
        self.assertEqual(r["score"], 0.0)

    def test_no_requirements_gives_none_with_note(self):
        r = S.score_posting("Nothing here.", PROFILE)
        self.assertIsNone(r["score"])
        self.assertIn("no requirements", r["note"])

    def test_structured_requirements_override_text(self):
        r = S.score_posting("", PROFILE, requirements=["Python", {"text": "Rust", "kind": "preferred"}])
        self.assertEqual([x["status"] for x in r["requirements"]], [S.MATCHED, S.MISSING])
        self.assertAlmostEqual(r["score"], round(100 * 1 / 1.5, 1))

    def test_better_profile_scores_higher(self):
        strong = dict(PROFILE, skills=PROFILE["skills"] + ["Kubernetes", "Terraform", "Airflow"])
        self.assertGreater(S.score_posting(POSTING, strong)["score"], self.r["score"])

    def test_aliases_in_profile(self):
        r = S.score_requirement({"text": "Experience with Snowflake", "kind": "required"},
                                {"skills": ["warehousing"], "aliases": {"warehousing": ["snowflake"]}})
        self.assertEqual(r["status"], S.MATCHED)

    def test_load_profile_from_file_and_rank(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "p.json")
        with open(path, "w") as f:
            json.dump(PROFILE, f)
        self.assertEqual(S.load_profile(path)["skills"][0], "Python")
        ranked = S.rank([{"id": 1, "coverage_score": None}, {"id": 2, "coverage_score": 10}, {"id": 3, "coverage_score": 50}])
        self.assertEqual([p["id"] for p in ranked], [3, 2, 1])


class StructureTests(unittest.TestCase):
    def test_html_structure_survives_into_requirements(self):
        from joblens import liveness as L
        html = ("<html><title>Engineer</title><body><h2>Requirements</h2><ul><li>Python &amp; SQL</li>"
                "<li>Docker</li></ul><h2>Benefits</h2><ul><li>Snacks</li></ul></body></html>")
        text = L.structure_text(html)
        self.assertIn("- Python & SQL", text)
        self.assertEqual([r["text"] for r in S.extract_requirements(text)], ["Python & SQL", "Docker"])

    def test_markdown_passes_through(self):
        md = "## Requirements\n\n* Python\n* SQL\n"
        self.assertEqual(len(S.extract_requirements(__import__("joblens.liveness", fromlist=["x"]).structure_text(md))), 2)


if __name__ == "__main__":
    unittest.main()
