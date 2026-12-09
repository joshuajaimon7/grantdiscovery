"""
Offline tests for the Grant Opportunity Engine. No network needed.

Run:  python3 -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import opportunity_engine as oe  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "grantsgov_sample.json"
TODAY = date(2026, 11, 28)


def make(hit=None, synopsis=None, forecast=None):
    """Build a fake Grants.gov record."""
    h = {"id": "1", "number": "TEST-1", "title": "Rural youth STEM education", "agency": "Test Agency",
         "openDate": "11/01/2026", "closeDate": "01/15/2027", "oppStatus": "posted"}
    h.update(hit or {})
    detail = {}
    if synopsis is not None:
        s = {"applicantTypes": [{"id": "12", "description": "Nonprofits having a 501(c)(3) status"}],
             "applicantEligibilityDesc": "", "awardFloor": "10000", "awardCeiling": "50000",
             "costSharing": False, "responseDateStr": "2027-01-15-00-00-00",
             "fundingActivityCategories": [{"id": "ED", "description": "Education"}],
             "synopsisDesc": "<p>Supports informal STEM learning for rural youth.</p>"}
        s.update(synopsis)
        detail["synopsis"] = s
    if forecast is not None:
        detail["forecast"] = forecast
    return h, detail


def screened(**kw):
    h, d = make(**kw)
    return oe.screen(oe.build_opportunity(h, d), TODAY)


class Normalising(unittest.TestCase):
    def test_award_range(self):
        o = screened(synopsis={})
        self.assertEqual(o.award_text, "$10,000 – $50,000")

    def test_placeholder_amounts_are_not_stated(self):
        for floor, ceiling in [("none", "none"), ("0", "0"), ("1", None), (None, "")]:
            o = screened(synopsis={"awardFloor": floor, "awardCeiling": ceiling})
            self.assertEqual(o.award_text, "not stated", (floor, ceiling))

    def test_far_future_deadline_is_rolling(self):
        o = screened(synopsis={"responseDateStr": "2099-12-31-00-00-00"})
        self.assertIsNone(o.close_date)
        self.assertIn("rolling", o.close_date_note)

    def test_html_is_stripped_and_unescaped(self):
        o = screened(hit={"title": "Arts &amp; Science"}, synopsis={"synopsisDesc": "<p>A&nbsp;<b>bold</b> idea</p>"})
        self.assertEqual(o.title, "Arts & Science")
        self.assertEqual(o.summary, "A bold idea")


class Screening(unittest.TestCase):
    def test_nonprofit_type_is_eligible(self):
        o = screened(synopsis={})
        self.assertEqual(o.verdict, "eligible")

    def test_closed_is_closed(self):
        o = screened(synopsis={"responseDateStr": "2026-11-01-00-00-00"})
        self.assertEqual(o.verdict, "closed")

    def test_other_type_needs_review(self):
        o = screened(synopsis={"applicantTypes": [{"id": "25", "description": "Others"}]})
        self.assertEqual(o.verdict, "needs review")

    def test_government_only_is_not_eligible(self):
        o = screened(synopsis={"applicantTypes": [{"id": "00", "description": "State governments"}]})
        self.assertEqual(o.verdict, "not eligible")

    def test_audit_language_needs_review_with_quote(self):
        o = screened(synopsis={"applicantEligibilityDesc": "Applicants must submit an audited financial statement."})
        self.assertEqual(o.verdict, "needs review")
        self.assertTrue(any("audit" in e.lower() for e in o.evidence))

    def test_university_language_needs_review(self):
        o = screened(synopsis={"applicantEligibilityDesc": "Institutions of higher education may apply."})
        self.assertEqual(o.verdict, "needs review")

    def test_cost_sharing_needs_review(self):
        o = screened(synopsis={"costSharing": True})
        self.assertEqual(o.verdict, "needs review")

    def test_huge_minimum_award_is_flagged(self):
        o = screened(synopsis={"awardFloor": "5000000", "awardCeiling": "9000000"})
        self.assertTrue(any(f.startswith("Minimum award") for f in o.flags))

    def test_forecast_is_flagged(self):
        h, d = make(hit={"oppStatus": "forecasted", "closeDate": ""},
                    forecast={"applicantTypes": [{"id": "12", "description": "Nonprofits"}],
                              "estApplicationResponseDateStr": "2027-03-01-00-00-00"})
        o = oe.screen(oe.build_opportunity(h, d), TODAY)
        self.assertTrue(any("Forecast" in f for f in o.flags))
        self.assertEqual(o.close_date_note, "estimated")


class Relevance(unittest.TestCase):
    def test_program_beats_clinical_research(self):
        good = screened(synopsis={})
        bad = screened(hit={"title": "Clinical trial research for postdoctoral investigators"},
                       synopsis={"fundingActivityCategories": [{"id": "HL", "description": "Health"}],
                                 "synopsisDesc": "Biomedical research."})
        self.assertGreater(good.relevance, bad.relevance)
        self.assertLess(bad.relevance, 0)

    def test_top_picks_need_program_category_and_fit(self):
        good = screened(synopsis={})
        research = screened(hit={"id": "2", "title": "Science and engineering research"},
                            synopsis={"fundingActivityCategories": [{"id": "ST", "description": "Science"}]})
        oe.pick_top([good, research])
        self.assertTrue(good.top_pick)
        self.assertFalse(research.top_pick)


class RealSample(unittest.TestCase):
    """Saved Grants.gov responses from November 27, 2026."""

    def test_sample_end_to_end(self):
        raw = json.loads(FIXTURE.read_text())
        opps, meta = oe.run(raw, TODAY)
        by_title = {o.title: o for o in opps}
        humanities = by_title["Public Humanities Projects"]
        self.assertEqual(humanities.verdict, "eligible")
        self.assertTrue(humanities.top_pick)
        maths = by_title["Mathematical Sciences Infrastructure Program"]
        self.assertFalse(maths.top_pick)
        self.assertEqual(meta["counts"]["listings"], len(raw))

        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            oe.write_json(out / "o.json", opps, meta)
            oe.write_csv(out / "o.csv", opps)
            oe.write_html(out / "o.html", opps, meta, oe.load_indiana_sources())
            page = (out / "o.html").read_text()
            self.assertIn("Public Humanities Projects", page)
            self.assertIn("Indiana sources", page)
            self.assertIn('href="opportunities.csv"', page)
            self.assertNotIn("<script>alert", page)

    def test_html_escapes_listing_text(self):
        h, d = make(hit={"title": "<script>alert(1)</script>"}, synopsis={})
        opps, meta = oe.run([{"hit": h, "detail": d, "searches": ["x"]}], TODAY)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "o.html"
            oe.write_html(p, opps, meta, [])
            self.assertNotIn("<script>alert(1)</script>", p.read_text())


class Outputs(unittest.TestCase):
    def test_missing_deadline_gets_a_note(self):
        o = screened(synopsis={"responseDateStr": None}, hit={"closeDate": ""})
        self.assertIsNone(o.close_date)
        self.assertIn("not stated", o.close_date_note)

    def test_forecast_without_date_says_not_announced(self):
        h, d = make(hit={"oppStatus": "forecasted", "closeDate": ""},
                    forecast={"applicantTypes": [{"id": "12", "description": "Nonprofits"}]})
        o = oe.build_opportunity(h, d)
        self.assertIn("not yet announced", o.close_date_note)

    def test_csv_leaves_out_closed_and_unscreened(self):
        open_ = screened(synopsis={})
        closed = screened(hit={"id": "2"}, synopsis={"responseDateStr": "2026-01-01-00-00-00"})
        h, _ = make(hit={"id": "3", "title": "Unrelated"})
        unscreened = oe.build_opportunity(h, None); unscreened.verdict = "not screened"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "o.csv"
            oe.write_csv(p, [open_, closed, unscreened])
            rows = p.read_text().strip().splitlines()
        self.assertEqual(len(rows), 2)  # header + the open opportunity

    def test_every_shown_row_meets_acceptance_criteria(self):
        opps, _ = oe.run(json.loads(FIXTURE.read_text()), TODAY)
        for o in opps:
            if o.verdict in ("closed", "not screened"):
                continue
            self.assertTrue(o.close_date or o.close_date_note, o.title)
            self.assertTrue(o.award_text, o.title)
            self.assertTrue(o.reasons, o.title)


if __name__ == "__main__":
    unittest.main()
