import os
import tempfile
import unittest

from joblens import preflight as P, receipts

BODY = "We are hiring a Data Engineer to build pipelines for our analytics platform. " * 3
GH = "https://boards.greenhouse.io/acme/jobs/1"


def ev(text, url=GH, **policy):
    return P.evaluate(url, BODY + text, P.load_policy(None, **policy))


def rules(res):
    return {r["rule"] for r in res["reasons"]}


class PolicyTests(unittest.TestCase):
    def test_defaults_and_overrides(self):
        p = P.load_policy(None, max_min_years_experience=2, ats_routes={"lever": "cli"})
        self.assertEqual(p["max_min_years_experience"], 2)
        self.assertEqual(p["ats_routes"]["lever"], "cli")
        self.assertEqual(p["ats_routes"]["greenhouse"], "browser_wave")
        self.assertIsNone(P.load_policy(None, max_min_years_experience=None)["max_min_years_experience"])

    def test_unknown_key_rejected(self):
        with self.assertRaises(ValueError):
            P.load_policy({"block_everything": True})

    def test_policy_file(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "preflight.json")
        with open(path, "w") as f:
            f.write('{"allowed_work_modes": ["remote"]}')
        self.assertEqual(P.load_policy(path)["allowed_work_modes"], ["remote"])


class RuleTests(unittest.TestCase):
    def test_clean_posting_passes_with_route(self):
        r = ev("Requirements: Python and SQL. 2+ years of experience. Fully remote.")
        self.assertEqual(r["verdict"], P.PASS)
        self.assertEqual((r["ats"], r["route"], r["work_mode"]), ("greenhouse", "browser_wave", "remote"))
        self.assertEqual(r["reasons"], [])

    def test_clearance_hard_stop(self):
        r = ev("Candidates must hold an active TS/SCI clearance.")
        self.assertEqual(r["verdict"], P.HARD_STOP)
        self.assertIn("clearance", rules(r))
        self.assertEqual(r["route"], "none")

    def test_negated_clearance_is_not_a_stop(self):
        self.assertEqual(ev("No security clearance is required.")["verdict"], P.PASS)

    def test_clearance_rule_can_be_disabled(self):
        self.assertEqual(ev("Secret clearance required.", block_clearance=False)["verdict"], P.PASS)

    def test_min_years_over_cap(self):
        r = ev("Requirements: 7+ years of professional software experience.")
        self.assertEqual(r["verdict"], P.HARD_STOP)
        reason = [x for x in r["reasons"] if x["rule"] == "min_years_experience"][0]
        self.assertIn("7", reason["detail"])

    def test_min_years_boundary_and_range_uses_lower_bound(self):
        self.assertEqual(ev("5 years of experience with Python.")["verdict"], P.PASS)         # == cap
        self.assertEqual(ev("3-8 years of relevant experience.")["verdict"], P.PASS)           # lower bound 3
        self.assertEqual(ev("Minimum of 6 years in data roles.")["verdict"], P.HARD_STOP)

    def test_preferred_years_ignored(self):
        self.assertEqual(ev("10+ years of experience is a plus.")["verdict"], P.PASS)

    def test_years_rule_disabled_with_none(self):
        self.assertEqual(ev("12 years of experience.", max_min_years_experience=None)["verdict"], P.PASS)

    def test_attestation_hard_stop_and_whitelist(self):
        t = "By applying you attest that you hold a valid professional license."
        self.assertEqual(ev(t)["verdict"], P.HARD_STOP)
        self.assertIn("attestation", rules(ev(t)))
        self.assertEqual(ev(t, attestations_ok=["attests_license"])["verdict"], P.PASS)
        self.assertEqual(ev(t, block_false_attestations=False)["verdict"], P.PASS)

    def test_reference_contacts_hard_stop(self):
        r = ev("Please provide three professional references with phone and email.")
        self.assertEqual(r["verdict"], P.HARD_STOP)
        self.assertIn("reference_contacts", rules(r))
        self.assertEqual(ev("Please provide three references.", require_reference_contacts_stop=False)["verdict"], P.PASS)

    def test_work_mode_policy(self):
        self.assertEqual(ev("This role is fully on-site in our office.", allowed_work_modes=["remote", "hybrid"])["verdict"], P.HARD_STOP)
        self.assertEqual(ev("This is a hybrid role.", allowed_work_modes=["remote", "hybrid"])["verdict"], P.PASS)
        unknown = P.evaluate(GH, "x" * 200 + " build things well", P.load_policy(None, allowed_work_modes=["remote"]))
        self.assertEqual(unknown["verdict"], P.MANUAL_REVIEW)
        self.assertIn("work_mode_unknown", rules(unknown))

    def test_explicit_work_mode_beats_text(self):
        r = P.evaluate(GH, BODY, P.load_policy(None, allowed_work_modes=["remote"]), work_mode="Remote")
        self.assertEqual(r["verdict"], P.PASS)

    def test_empty_text_is_manual_review_not_pass(self):
        r = P.evaluate(GH, "", P.load_policy())
        self.assertEqual(r["verdict"], P.MANUAL_REVIEW)
        self.assertEqual(r["route"], "manual")

    def test_hard_stop_outranks_manual_review(self):
        r = P.evaluate(GH, "Active secret clearance required. " + "x" * 100, P.load_policy(None, allowed_work_modes=["remote"]))
        self.assertEqual(r["verdict"], P.HARD_STOP)
        self.assertGreaterEqual(len(r["reasons"]), 2)

    def test_ats_detection_and_routing(self):
        cases = {"https://jobs.lever.co/acme/1": ("lever", "browser_wave"),
                 "https://jobs.ashbyhq.com/acme/1": ("ashby", "browser_wave"),
                 "https://acme.wd5.myworkdayjobs.com/x/job/1": ("workday", "manual"),
                 "https://acme.icims.com/jobs/1": ("icims", "manual"),
                 "https://careers.acme.test/jobs/1": ("custom", "manual")}
        for url, (ats, route) in cases.items():
            r = P.evaluate(url, BODY, P.load_policy())
            self.assertEqual((r["ats"], r["route"]), (ats, route), url)

    def test_blocked_ats(self):
        r = P.evaluate("https://acme.icims.com/jobs/1", BODY, P.load_policy(None, blocked_ats=["icims"]))
        self.assertEqual(r["verdict"], P.HARD_STOP)

    def test_policy_hash_changes_with_policy(self):
        a = P.evaluate(GH, BODY, P.load_policy())["policy_sha256"]
        b = P.evaluate(GH, BODY, P.load_policy(None, block_clearance=False))["policy_sha256"]
        self.assertNotEqual(a, b)


class ReceiptTests(unittest.TestCase):
    def test_run_writes_chained_receipt(self):
        d = tempfile.mkdtemp()
        log = receipts.ReceiptLog(os.path.join(d, "r.jsonl"))
        res, rc = P.run(GH, BODY + "Secret clearance required.", receipts=log)
        res2, rc2 = P.run(GH, BODY, receipts=log)
        self.assertEqual((rc["status"], rc["source"]), ("HARD_STOP", "preflight"))
        self.assertIn("clearance=HARD_STOP", rc["reason"])
        self.assertEqual(rc2["prev"], rc["receipt_hash"])
        self.assertEqual(receipts.verify_file(log.path), (True, 2, []))


if __name__ == "__main__":
    unittest.main()
