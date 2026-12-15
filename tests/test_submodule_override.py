"""Which repo a --submodule PR or branch is fetched from (harness/build.py submodule_override): the submodule's
origin when it names that repo, else the repo it names, a fork's PR included (its pull/N/head is on the fork)."""
import tempfile
import unittest
from pathlib import Path

from harness.build import HarnessError, submodule_override

GITMODULES = """[submodule "TandemKit"]
\tpath = TandemKit
\turl = {url}
"""


class SubmoduleOverride(unittest.TestCase):
    def checkout(self, url: str = "https://github.com/jwoglom/TandemKit.git") -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = Path(tmp.name)
        (src / ".gitmodules").write_text(GITMODULES.format(url=url))
        return src

    def test_a_pr_on_the_submodules_own_repo_comes_from_origin(self):
        for spec in ("jwoglom/TandemKit#395", "https://github.com/jwoglom/TandemKit/pull/395",
                     "JWOGLOM/tandemkit#395"):
            ov = submodule_override(spec, self.checkout())
            self.assertEqual((ov.name, ov.ref, ov.url), ("TandemKit", "pr/395", None), spec)
        self.assertEqual(submodule_override("jwoglom/TandemKit#395", self.checkout()).pr, "jwoglom/TandemKit#395")

    def test_origin_over_ssh_is_the_same_repo(self):
        ov = submodule_override("jwoglom/TandemKit#395", self.checkout("git@github.com:jwoglom/TandemKit.git"))
        self.assertIsNone(ov.url)

    def test_a_pr_on_a_fork_comes_from_the_fork_not_origins_pr_of_that_number(self):
        for spec in ("someone/TandemKit#3", "https://github.com/someone/TandemKit/pull/3"):
            ov = submodule_override(spec, self.checkout())
            self.assertEqual((ov.ref, ov.url, ov.pr),
                             ("pr/3", "https://github.com/someone/TandemKit.git", "someone/TandemKit#3"), spec)

    def test_a_forks_branch_comes_from_the_fork(self):
        ov = submodule_override("someone/TandemKit@feat/x", self.checkout())
        self.assertEqual((ov.ref, ov.url, ov.pr), ("feat/x", "https://github.com/someone/TandemKit.git", None))
        self.assertIsNone(submodule_override("jwoglom/TandemKit@feat/x", self.checkout()).url)

    def test_a_repo_that_is_no_submodule_is_refused(self):
        with self.assertRaises(HarnessError):
            submodule_override("someone/OmnipodKit#3", self.checkout())

    def test_name_forms_are_unchanged(self):
        self.assertEqual(submodule_override("TandemKit@pr/7", self.checkout()).url, None)
        ov = submodule_override("TandemKit=https://github.com/someone/TandemKit#feat/x", self.checkout())
        self.assertEqual((ov.ref, ov.url), ("feat/x", "https://github.com/someone/TandemKit"))


if __name__ == "__main__":
    unittest.main()
