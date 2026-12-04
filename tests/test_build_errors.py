"""What a failed xcodebuild puts in the harness's failure message (harness/build.py build_failure_lines)."""
import unittest

from harness.build import build_failure_lines

DEPS = ("error: unable to open dependencies file (/dd/Build/Intermediates.noindex/Trio.build/Debug-watchsimulator/"
        "Trio Watch App.build/assetcatalog_dependencies_thinned) (in target 'Trio Watch App' from project 'Trio')")


class BuildFailureLines(unittest.TestCase):
    def test_plain_errors_are_kept_alone(self):
        lines = ["CompileSwift normal arm64", "/src/A.swift:3:5: error: cannot find 'x' in scope",
                 "/src/B.swift:9:1: warning: unused variable 'icon'", "** BUILD FAILED **"]
        self.assertEqual(build_failure_lines(lines), ["/src/A.swift:3:5: error: cannot find 'x' in scope"])

    def test_asset_catalog_error_brings_actools_warnings_and_a_hint(self):
        lines = ["CompileAssetCatalogVariant thinned /dd/... /src/Trio/Resources/Icons/liqglass.icon",
                 "/src/Trio/Resources/Icons/liqglass.icon: warning: Icon export exited with status 255, signal 0",
                 "/src/Trio/Resources/Icons/liqglass.icon: warning: Icon export exited with status 255, signal 0",
                 "var error: Error?", DEPS, "** BUILD FAILED **"]
        out = build_failure_lines(lines, "/Applications/Xcode_26.2.app")
        self.assertEqual(out[0], lines[1])
        self.assertEqual(out[1], DEPS)
        self.assertEqual(len(out), 3)          # the repeated warning once
        self.assertIn("Xcode_26.2.app", out[2])
        self.assertIn(".icon", out[2])

    def test_hint_without_a_configured_xcode(self):
        self.assertIn("TH_XCODE_APP", build_failure_lines([DEPS])[-1])

    def test_only_the_last_twenty_errors(self):
        lines = [f"/src/F{i}.swift:1:1: error: e{i}" for i in range(30)]
        out = build_failure_lines(lines)
        self.assertEqual(len(out), 20)
        self.assertTrue(out[0].endswith("e10"))


if __name__ == "__main__":
    unittest.main()
