import importlib.util
import tempfile
import unittest
from pathlib import Path

from harness.report import VERDICT_LABEL

CI = Path(__file__).resolve().parents[1] / "ci"


def load(name):
    spec = importlib.util.spec_from_file_location(name, CI / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


H = load("highlights")


class Parse(unittest.TestCase):
    def test_well_formed_answer(self):
        doc = H.parse('Here: {"verdict": "works", "summary": "a \\"quoted\\" word", "highlights": []} done')
        self.assertEqual(doc["summary"], 'a "quoted" word')

    def test_unescaped_quotes_in_prose_and_a_raw_newline(self):
        raw = ('{"verdict": "works", "summary": "No spurious "Pump Event Not Counted" alert.\nSecond paragraph.", '
               '"highlights": [{"screenshot": "screenshots/a.png", "caption": "the "Done" button"}]}')
        doc = H.parse(raw)
        self.assertEqual(doc["summary"], 'No spurious "Pump Event Not Counted" alert.\nSecond paragraph.')
        self.assertEqual(doc["highlights"][0]["caption"], 'the "Done" button')

    def test_still_refuses_what_it_cannot_mend(self):
        with self.assertRaises(ValueError):
            H.parse("no object here")
        with self.assertRaises(ValueError):
            H.parse('{"verdict": "works", "summary": "a "b", c"}')


class Validate(unittest.TestCase):
    def check(self, **doc):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "a.png").touch()
            return H.validate({"summary": "s", "highlights": [{"screenshot": "a.png"}], **doc}, run)

    def test_a_partial_verdict_keeps_its_gap_on_one_short_line(self):
        doc = self.check(verdict="Partial", gap="`Profile`  switching\nnot tested. ")
        self.assertEqual((doc["verdict"], doc["gap"]), ("partial", "Profile switching not tested"))
        self.assertEqual(len(self.check(verdict="partial", gap="x" * 300)["gap"]), H.MAX_GAP)

    def test_a_missing_gap_is_no_reason_to_lose_the_review(self):
        for gap in (None, "", " . "):
            self.assertNotIn("gap", self.check(verdict="partial", gap=gap))

    def test_only_a_partial_verdict_has_a_gap(self):
        self.assertNotIn("gap", self.check(verdict="works", gap="nothing"))

    def test_an_unknown_verdict_is_refused(self):
        with self.assertRaises(ValueError):
            self.check(verdict="mostly")


class Labels(unittest.TestCase):
    def test_every_verdict_has_the_same_label_in_the_report_and_the_job_summary(self):
        self.assertEqual(set(VERDICT_LABEL), H.VERDICTS)
        self.assertEqual(VERDICT_LABEL, load("summary").VERDICTS)

    def test_the_prompt_offers_every_verdict(self):
        prompt = (CI / "highlights-prompt.md").read_text().format(run_dir="r", extra="")
        for verdict in H.VERDICTS:
            self.assertIn(f'"{verdict}"', prompt)
            self.assertIn(f"- `{verdict}`:", prompt)


if __name__ == "__main__":
    unittest.main()
