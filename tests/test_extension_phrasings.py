"""The extension's matching rules against real application-form wording (2026-10-01).

extension/test/phrasings.json holds questions copied from public Greenhouse, Lever, Ashby, Workable and Workday
application forms, each with the form it came from and what the extension must do with it: fill one key,
fill nothing, or skip it outright (sensitive questions and bot-trap fields). The real matcher.js and
rules.json run in Node through extension/test/label_harness.js, so this tests the shipped code, not a copy.

    python3 -m unittest tests.test_extension_phrasings
"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "extension" / "test" / "phrasings.json"
HARNESS = ROOT / "extension" / "test" / "label_harness.js"


def run_matcher(items: list[dict]) -> list[dict]:
    out = subprocess.run(["node", str(HARNESS)], input=json.dumps(items), capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


@unittest.skipUnless(shutil.which("node"), "node is needed to run the extension's matcher")
class RealPhrasings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.items = json.loads(CORPUS.read_text())["phrasings"]
        cls.results = run_matcher(cls.items)

    def test_every_real_phrasing_gets_the_expected_outcome(self):
        wrong = []
        for it, res in zip(self.items, self.results):
            got = "skip" if res["skipped"] else res["key"]
            if res["ambiguous"]:
                got = "ambiguous:" + "/".join(res["ambiguous"])
            if got != it["expect"]:
                wrong.append(f"  expected {it['expect']!r:28} got {got!r:28} {it['label'][:90]!r} ({it['provider']})")
        self.assertFalse(wrong, f"{len(wrong)} of {len(self.items)} real phrasings wrong:\n" + "\n".join(wrong))

    def test_related_suggestions_on_real_questions_no_rule_knows(self):
        # A question worded unlike any rule is offered the saved answer on the same topic, as a suggestion
        # the person presses. These must offer exactly the expected answer, or nothing.
        items = json.loads(CORPUS.read_text())["related"]
        wrong = [f"  expected {it['related']!r:26} got {res['related']!r:26} {it['label'][:80]!r}"
                 for it, res in zip(items, run_matcher(items)) if res["key"] is None and res["related"] != it["related"] or res["key"] is not None]
        self.assertFalse(wrong, "\n".join(wrong))
        for it in items:
            self.assertTrue(it["source"].startswith("https://"), it["label"])

    def test_the_corpus_is_real_and_sourced(self):
        for it in self.items:
            self.assertTrue(it["source"].startswith("https://"), it["label"])
            self.assertIn(it["provider"], ("greenhouse", "lever", "ashby", "workday", "workable"))

    def test_every_expected_key_exists_in_the_rules_and_the_catalogue(self):
        from app.workspace import screening
        rules = json.loads((ROOT / "extension" / "rules.json").read_text())
        for key in {it["expect"] for it in self.items if it["expect"] not in (None, "skip")}:
            self.assertIn(key, rules["keys"], key)
            if rules["keys"][key].get("compose") and key not in screening.CATALOG:
                # built from saved answers ("Location" from city and state): every part must be a real answer
                parts = set(re.findall(r"\{([a-z0-9_]+)\}", " ".join(rules["keys"][key]["compose"])))
                self.assertTrue(parts and parts <= set(screening.CATALOG), (key, parts))
            else:
                self.assertIn(key, screening.CATALOG, key)


if __name__ == "__main__":
    unittest.main()
