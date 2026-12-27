"""The 2026-10-21 checks in app/legacy_patches.py: the career total attached to one skill, "enterprise" clients,
a percentage its own figures contradict, AWS services slipped into a skills entry, the "safety rails" Ruby false
positive, and the other dash characters. (FinTech clients are his own too; that check was removed the same day.)

Every sentence below is from a real run (npLxnnQZ4qM and Hi4U8dLABV0, 2026-10-20/21).

    ./venv/bin/python -m unittest tests.test_overreach_checks
"""

from __future__ import annotations

import copy
import os
import unittest
from unittest import mock

from app import legacy_patches as lp

MASTER = {
    "summary": "Software engineer with 4.5+ years of experience in trading systems, retail automation and AI products.",
    "skills": {"languages": ["Python", "C"], "tools": ["AWS (Lambda, S3, API Gateway, CloudWatch, IAM)", "Docker"]},
    "experience": [{"company": "KloudC LLC", "bullets": [
        "Backend engineer on a 15-person distributed team building systems for B2B retail and FinTech clients.",
        "Replaced manual SVN deployments (5 to 10 min for minor updates, up to 1 hr for a fresh setup) with Jenkins, "
        "cutting deployment to under 5 minutes, a 90% improvement."]}],
}


def flags(summary="", bullets=()):
    t = {"summary": summary, "experience": [{"company": "KloudC LLC", "bullets": list(bullets)}]}
    return lp._overreach_review_flags(t, copy.deepcopy(MASTER))


class CareerYearsOnOneSkill(unittest.TestCase):
    def test_flagged(self):
        for s in ("Software engineer with an M.S. and 4.5+ years of Python development experience spanning trading.",
                  "Software engineer with 4.5+ years building and shipping production AI systems.",
                  "Full-stack software engineer with 4.5+ years shipping production agentic systems.",
                  "Software engineer with 4.5+ years of production Python experience."):
            out = flags(s)
            self.assertEqual(len(out), 1, s)
            self.assertIn("attaches the whole career", out[0])

    def test_not_flagged(self):
        for s in ("Software engineer with 4.5+ years of experience building backend services.",
                  "Backend engineer with 4.5+ years building production systems in Python, FastAPI, and AWS.",
                  "Spent 2 years of C development on the exchange engine.",
                  "Software engineer with 4.5+ years delivering production-grade software across trading systems."):
            self.assertEqual(flags(s), [], s)


class WidenedChecks(unittest.TestCase):
    """Run eKsYZphMmTc (2026-11-04): forms the first version missed, and the fixed wording that must pass."""

    def test_more_career_years_forms_are_flagged(self):
        for s in ("Backend software engineer with 4.5+ years building production-grade Python services, REST APIs.",
                  "Software engineer with 4.5+ years designing distributed, high-availability systems and services.",
                  "AI Integration Engineer candidate with 4.5+ years of software engineering experience building "
                  "Claude Code-driven, AI-integrated production systems.",
                  "Full-stack engineer with 4.5+ years building deterministic, production-grade systems.",
                  "AI software engineer with 4.5+ years building production LLM-powered applications."):
            out = [f for f in flags(s) if "attaches the whole career" in f]
            self.assertEqual(len(out), 1, s)

    def test_distributed_and_microservices_are_claims(self):
        for b in ("Served as sole full-time developer on a 9-layer distributed C matching engine.",
                  "Comfortable debugging unfamiliar distributed systems under pressure.",
                  "Shipped microservices for ExampleERP, a B2B ERP platform on AWS."):
            self.assertTrue(any("claims" in f for f in lp._claim_review_flags(
                {"summary": "", "experience": [{"company": "KloudC LLC", "bullets": [b]}]}, copy.deepcopy(MASTER))), b)

    def test_the_fixed_wording_passes(self):
        for s in ("Software engineer with 4.5+ years of experience in Python backend services and low-latency C and "
                  "C++ systems, including two years as sole developer on a C matching engine.",
                  "Software engineer with 4.5+ years of experience across Python backends and a C trading engine, "
                  "building production Python services.",
                  "Software engineer with 4.5+ years of experience, now building AI-integrated production systems "
                  "with the Claude API and Claude Code.",
                  "Backend engineer on a 15-person distributed engineering team, turning client needs into services."):
            self.assertEqual(flags(s), [], s)
            self.assertEqual(lp._claim_review_flags({"summary": s, "experience": []}, copy.deepcopy(MASTER)), [], s)


class ClientsWording(unittest.TestCase):
    def test_fintech_clients_are_his_too(self):
        # Soma, 2026-10-21: some of the clients he was embedded with are FinTech, so this is true
        self.assertEqual(flags("Engineer owning requirements-to-production as an embedded engineer for B2B retail "
                               "and FinTech clients."), [])

    def test_enterprise_clients(self):
        self.assertTrue(flags("Building agentic AI systems end-to-end for enterprise and retail clients."))
        m = copy.deepcopy(MASTER)
        m["summary"] += " Worked with enterprise clients."
        t = {"summary": "Served enterprise clients.", "experience": []}
        self.assertEqual(lp._overreach_review_flags(t, m), [])


class PercentArithmetic(unittest.TestCase):
    def test_contradicted_percentage_is_flagged(self):
        out = flags(bullets=["Replaced manual SVN deployments with the division's first Jenkins pipelines, cutting "
                             "deployment time 90% from 5-10 minutes to under 5 minutes."])
        self.assertEqual(len(out), 1)
        self.assertIn("90%", out[0])
        self.assertTrue(flags(bullets=["Cutting deployment time 90% from 5-10 minutes for minor updates to under 5 minutes."]))

    def test_consistent_or_unrelated_figures_pass(self):
        for b in ("Cut deployment time 90% from up to 1 hour to under 5 minutes.",
                  "Cut deployment time 90% from up to an hour to under 5 minutes.",
                  "Cut CI build and test time 60% (20 to 8 minutes) with parallel jobs and caching.",
                  "Cut CI build and test time 60 percent (20 to 8 minutes) with parallel jobs and caching, "
                  "automating S3-triggered Lambda reporting at 99.9% accuracy.",
                  "Cut P99 latency jitter 30% and reduced end-to-end latency by 0.5 to 1.0ms.",
                  "Cut deployment time 90% to under 5 minutes."):
            self.assertEqual(flags(bullets=[b]), [], b)


class SkillSubitems(unittest.TestCase):
    def tailored(self):
        return {"summary": "", "experience": [], "adjacent_skills_added": [{"skill": "C#", "basis": "C"}],
                "skills": {"languages": ["Python", "C#"],
                           "tools": ["AWS (Lambda, S3, API Gateway, CloudWatch, IAM, EC2, RDS)", "Docker"],
                           "dynamic_categories": [{"category": "Frameworks", "entries": ["FastAPI"]}]}}

    def test_unnamed_services_move_and_aws_stays(self):
        t = self.tailored()
        with mock.patch.dict(os.environ, {"TAILOR_ADJACENT_SKILLS": "label"}):
            notes = lp._trim_skill_subitems(t, copy.deepcopy(MASTER))
        self.assertEqual(t["skills"]["tools"][0], "AWS (Lambda, S3, API Gateway, CloudWatch, IAM)")
        label = [c for c in t["skills"]["dynamic_categories"] if c["category"] == "Familiar with"]
        self.assertEqual(label[0]["entries"], ["AWS EC2", "AWS RDS"])
        self.assertTrue(notes)

    def test_one_familiar_with_line_after_the_adjacent_policy(self):
        t = self.tailored()
        with mock.patch.dict(os.environ, {"TAILOR_ADJACENT_SKILLS": "label"}), \
                mock.patch.object(lp, "_ORIG_VALIDATE_TAILORED", lambda *a, **k: []):
            lp._fixed_validate_tailored(t, copy.deepcopy(MASTER), None)
        labels = [c for c in t["skills"]["dynamic_categories"] if c["category"] == "Familiar with"]
        self.assertEqual(len(labels), 1)
        self.assertEqual(sorted(labels[0]["entries"]), ["AWS EC2", "AWS RDS", "C#"])
        self.assertIn("Docker", t["skills"]["tools"])

    def test_remove_policy_drops_them(self):
        t = self.tailored()
        with mock.patch.dict(os.environ, {"TAILOR_ADJACENT_SKILLS": "remove"}):
            lp._trim_skill_subitems(t, copy.deepcopy(MASTER))
        self.assertEqual(t["skills"]["tools"][0], "AWS (Lambda, S3, API Gateway, CloudWatch, IAM)")
        self.assertFalse(any(c["category"] == "Familiar with" for c in t["skills"]["dynamic_categories"]))


class RubyAndDashes(unittest.TestCase):
    def test_safety_rails_is_not_ruby(self):
        self.assertEqual(lp.unsupported_claims("Added write-path safety rails for price updates.", "{}"), [])
        self.assertEqual(lp.unsupported_claims("Built apps in Ruby on Rails.", "{}"), ["Ruby"])
        self.assertEqual(lp.unsupported_claims("Shipped Rails services.", "{}"), ["Ruby"])

    def test_other_dash_characters_and_spaced_hyphens(self):
        t = {"summary": "Owns it end to end − requirements, design and release.",
             "experience": [{"bullets": ["Own the platform end to end - requirements and design.", "Handled 5−6 million."]}]}
        lp._fix_dashes(t)
        self.assertEqual(t["summary"], "Owns it end to end, requirements, design and release.")
        self.assertEqual(t["experience"][0]["bullets"], ["Own the platform end to end, requirements and design.",
                                                         "Handled 5-6 million."])


if __name__ == "__main__":
    unittest.main()
