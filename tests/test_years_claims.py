"""Years-of-experience claims in tailored resumes stay as the master states them (app/legacy_patches.py).

    python3 -m unittest tests.test_years_claims
"""

import unittest

from app import legacy_patches as lp

MASTER = {"summary": "Software engineer with ~5 years of experience in trading systems and AI products.",
          "experience": [{"bullets": ["Spent two years as the sole full-time developer."]}]}


def fixed(text, master=MASTER):
    t = {"summary": text, "experience": [], "projects": []}
    lp._fix_inflated_years(t, master)
    return t["summary"]


class YearsClaims(unittest.TestCase):
    def test_plus_years_the_master_never_says_become_approximate(self):
        self.assertEqual(fixed("Engineer with 5+ years of experience."), "Engineer with ~5 years of experience.")

    def test_a_flat_number_the_master_states_as_approximate_becomes_approximate(self):
        # run OhTXt6XOKoc, 2026-10-03, Clarium
        self.assertEqual(fixed("Software engineer with 5 years of production experience."),
                         "Software engineer with ~5 years of production experience.")

    def test_everything_else_is_left_alone(self):
        for text in ("Engineer with ~5 years of experience.", "Spent two years as the sole developer.",
                     "Handled 5-6 million transactions.", "Cut a 3 years backlog."):
            self.assertEqual(fixed(text), text)
        self.assertEqual(fixed("I have 5 years of experience", {"summary": "5 years of experience"}),
                         "I have 5 years of experience")


class ExactYearsMaster(unittest.TestCase):
    # 2026-10-06: the master moved from "~5 years" to the exact "4.5+ years" (internship included)
    MASTER = {"summary": "Software engineer with 4.5+ years of experience in trading systems and AI products."}

    def test_any_figure_above_the_master_becomes_the_masters_phrase(self):
        for text in ("Engineer with 5+ years of experience.", "Engineer with ~5 years of experience.",
                     "Engineer with 5 years of production experience.", "Engineer with over 5 years of experience."):
            self.assertIn("4.5+ years", fixed(text, self.MASTER), text)
            self.assertNotIn("5 years", fixed(text, self.MASTER).replace("4.5+ years", ""), text)

    def test_the_master_figure_and_smaller_ones_stay(self):
        for text in ("Engineer with 4.5+ years of experience.", "Engineer with 4+ years of experience.",
                     "Spent 2 years as the sole developer.", "Spent two years as the sole developer."):
            self.assertEqual(fixed(text, self.MASTER), text)

    def test_spans_that_are_not_experience_stay(self):
        for text in ("Migrated 20 years of market data into S3.", "Kept a 10 years old codebase running.",
                     "Archived 7 years of order history."):
            self.assertEqual(fixed(text, self.MASTER), text)

    def test_other_career_phrasings_are_caught(self):
        self.assertEqual(fixed("Engineer with 5+ years building Python backends.", self.MASTER),
                         "Engineer with 4.5+ years building Python backends.")
        self.assertEqual(fixed("Engineer with 6 years in software.", self.MASTER), "Engineer with 4.5+ years in software.")


class ScaleClaims(unittest.TestCase):
    MASTER = {"summary": "C matching engine handling 5-6 million transactions a day, market data to thousands of users."}

    def fixed(self, text):
        t = {"summary": text, "experience": [], "projects": []}
        lp._fix_invented_scale(t, self.MASTER)
        return t["summary"]

    def test_a_scale_the_master_never_gives_is_removed(self):
        # run muPMr_bCcQU, 2026-10-06, Telnyx
        self.assertEqual(self.fixed("Built SQL-backed data pipelines processing hundreds of thousands of records. Debugged."),
                         "Built SQL-backed data pipelines. Debugged.")
        self.assertEqual(self.fixed("Served tens of millions of users across regions."), "Served users across regions.")

    def test_a_scale_the_master_supports_stays(self):
        for text in ("Systems processing millions of transactions daily.", "Links carrying market data to thousands of users."):
            self.assertEqual(self.fixed(text), text)


if __name__ == "__main__":
    unittest.main()
