"""The phone↔watch link check (harness/watchlink.py): detection from log lines, redaction, and how a lost link shows
in the run, the report and the job summary. No simulator: every input is text."""
import datetime as dt
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import watchlink as WL
from harness.report import Run, render_html, render_markdown

TZ = "-0500"


def trio(t: str, msg: str, cat: str = "Watch", lvl: str = "DEBUG", fn: str = "f") -> str:
    """A line of Trio's log as harness/applogs.py renders its store."""
    return f"[2026-11-29T{t}{TZ} {lvl}] [{cat}] AppleWatchManager.swift - {fn} - 1 - {msg}"


def old_trio(t: str, msg: str) -> str:
    """A line of older Trio's text log (category watchManager, emoji)."""
    return f"2026-09-25T{t}{TZ} [watchManager] AppleWatchManager.swift - f - 1 - {msg}"


def at(t: str) -> dt.datetime:
    return dt.datetime.fromisoformat(f"2026-11-29T{t}{TZ[:3]}:{TZ[3:]}")


WORKING_THEN_LOST = [
    trio("13:50:02", "Watch session activated, state 2, reachable: true", lvl="INFO"),
    trio("13:52:00", "Phone reachable: true", cat="Watch/Connectivity"),     # the Watch app's own line: ignored
    trio("13:55:10", "Watch requested bolus of 0.1 U", lvl="INFO"),
    trio("14:02:11", "Watch reachable: false"),
    trio("14:02:13", "Reactivating watch session"),
    trio("14:03:40", "Watch session activated, state 2, reachable: false", lvl="INFO"),
    trio("14:03:41", "Watch state skipped: no watch paired or app not installed"),
    trio("14:04:05", "Watch requested bolus of 0.2 U", lvl="INFO"),
    trio("14:04:09", "Watch not reachable, acknowledgment not sent"),
    trio("14:05:30", "Watch requested 10 g carbs at 2026-11-29 19:05:30 +0000", lvl="INFO"),
    trio("14:05:31", "Watch not reachable, acknowledgment not sent"),
    trio("14:07:00", "Watch session activated, state 2, reachable: false", lvl="INFO"),
]
NEVER_PAIRED = [
    trio("13:50:00", "Watch session set up, paired: false"),
    trio("13:50:01", "Watch session activated, state 2, reachable: false", lvl="INFO"),
    trio("13:50:01", "Watch state skipped: no watch paired or app not installed"),
    trio("13:51:30", "Watch session set up, paired: false"),
    trio("13:51:31", "Watch session activated, state 2, reachable: false", lvl="INFO"),
    trio("13:51:31", "Watch state skipped: no watch paired or app not installed"),
]
ALL_FINE = [
    trio("13:50:02", "Watch session activated, state 2, reachable: true", lvl="INFO"),
    trio("13:52:30", "Watch reachable: false"),                      # the Watch app went back to the clock
    trio("13:52:40", "Watch reachable: true"),
    trio("13:53:00", "Watch requested bolus of 0.1 U", lvl="INFO"),
    trio("13:53:05", "Enacted bolus via APS Manager: 0.1U", cat="Watch"),
    trio("13:58:00", "Watch reachable: false"),                      # and again at the end of the run
]


def events(lines, app="trio"):
    return WL.app_events("\n".join(lines), app)


class Detection(unittest.TestCase):
    def test_working_then_lost(self):
        res = WL.decide(events(WORKING_THEN_LOST))
        self.assertEqual(res["state"], WL.LOST)
        self.assertEqual(WL._time(res["lost_at"]), at("14:02:11"), "the drop starts at the first sign after the last up")
        self.assertEqual(WL._time(res["last_ok"]), at("13:55:10"), "the watch's last request that went through")
        self.assertEqual(WL._time(res["confirmed_at"]), at("14:03:41"))
        self.assertIn("isWatchAppInstalled", res["reason"])
        self.assertIn("also dropped 2 replies to the watch while the watch's requests still arrived", res["reason"])
        self.assertTrue(any("Watch state skipped" in e for e in res["evidence"]))
        self.assertFalse(any("Phone reachable" in e for e in res["evidence"]), "the Watch app's own lines are not the phone's")
        self.assertIn("LOST at 14:02:11", WL.summary_line(res))

    def test_never_paired(self):
        res = WL.decide(events(NEVER_PAIRED))
        self.assertEqual(res["state"], WL.NEVER)
        self.assertIsNone(res["lost_at"])
        self.assertIn("NEVER", WL.summary_line(res))

    def test_all_fine(self):
        res = WL.decide(events(ALL_FINE))
        self.assertEqual(res["state"], WL.OK, "reachability false alone (the Watch app not in front) is no drop")
        self.assertEqual(WL._time(res["last_ok"]), at("13:52:40"))
        self.assertEqual(res["drops"], [])

    def test_the_pr_1648_runs_sequence_is_still_lost_and_rests_on_the_gone_line(self):
        self.assertEqual(WL.decide(events(WORKING_THEN_LOST))["state"], WL.LOST)
        no_acks = [l for l in WORKING_THEN_LOST if "acknowledgment" not in l]
        self.assertEqual(WL.decide(events(no_acks))["state"], WL.LOST, "the gone line alone makes it")
        no_gone = [l for l in WORKING_THEN_LOST if "Watch state skipped" not in l]
        self.assertEqual(WL.decide(events(no_gone))["state"], WL.OK, "dropped replies alone do not")

    def test_older_trio_skip_line_after_an_up_is_ok(self):
        # its guard has isReachable too (`isPaired, isReachable, isWatchAppInstalled`): the Watch app not in front
        lines = [old_trio("10:00:00", "📱 Phone isReachable after activation: true"),
                 old_trio("10:05:00", "📱 Phone reachability changed: false"),
                 old_trio("10:05:30", "⌚️❌ Skipping setupWatchState - No Watch is paired or app not installed"),
                 old_trio("10:06:00", "⌚️ Watch not reachable for acknowledgment")]
        evs = WL.app_events("\n".join(lines))
        self.assertEqual([e.kind for e in evs], [WL.UP, WL.DOWN, WL.DOWN, WL.ACK])
        self.assertEqual(evs[2].text, "⌚️❌ Skipping setupWatchState - No Watch is paired or app not installed")
        res = WL.decide(evs)
        self.assertEqual(res["state"], WL.OK)
        self.assertEqual(len(res["soft"]), 3)

    def test_older_trio_gone_lines(self):
        # sendDataToWatch's guards: isPaired, then isWatchAppInstalled (whose message is cut short in that Trio)
        for gone in ("⌚️❌ No Watch is paired", "⌚️❌ Trio Watch app is"):
            lines = [old_trio("10:00:00", "📱 Phone isReachable after activation: true"),
                     old_trio("10:05:00", "📱 Phone reachability changed: false"), old_trio("10:05:30", gone)]
            res = WL.decide(WL.app_events("\n".join(lines)))
            self.assertEqual((res["state"], res["lost_at"][11:19]), (WL.LOST, "10:05:00"), gone)

    def test_current_trio_gone_lines(self):
        for gone in ("No watch paired", "Trio watch app not installed",
                     "Watch state skipped: no watch paired or app not installed"):
            self.assertEqual(events([trio("10:00:00", gone)])[0].kind, WL.GONE, gone)
        self.assertEqual(events([trio("10:00:00", "Watch session set up, paired: false")]), [],
                         "isPaired is read before activation there")

    def test_a_new_pairs_first_launch_then_linked_is_fine(self):
        # the phone links its apps seconds after the first launch, which finds no watch; the relaunch does
        lines = [trio("13:50:01", "Watch state skipped: no watch paired or app not installed"),
                 trio("13:50:40", "Watch session activated, state 2, reachable: true", lvl="INFO")]
        res = WL.decide(events(lines))
        self.assertEqual((res["state"], res["drops"]), (WL.OK, []))

    def test_a_drop_that_came_back_is_kept_but_not_lost(self):
        lines = ALL_FINE[:1] + [trio("13:51:00", "Watch reachable: false"),
                                trio("13:51:05", "Watch state skipped: no watch paired or app not installed"),
                                trio("13:54:00", "Watch reachable: true")]
        res = WL.decide(events(lines))
        self.assertEqual(res["state"], WL.OK)
        self.assertEqual(len(res["drops"]), 1)
        self.assertEqual(res["drops"][0]["from"][11:19], "13:51:00")

    def test_dropped_replies_alone_after_an_up_are_ok_and_soft(self):
        # sendAcknowledgment's guard is isReachable alone, and a PR may break the reply path itself
        lines = ALL_FINE[:1] + [trio("13:51:00", "Watch requested bolus of 0.1 U"),
                                trio("13:51:09", "Watch not reachable, acknowledgment not sent"),
                                trio("13:52:00", "Watch requested bolus of 0.2 U"),
                                trio("13:52:09", "Watch not reachable, acknowledgment not sent"),
                                trio("13:53:09", "Watch not reachable, acknowledgment not sent")]
        res = WL.decide(events(lines))
        self.assertEqual(res["state"], WL.OK)
        self.assertEqual(res["soft"], ["13:51:09 app: Watch not reachable, acknowledgment not sent",
                                       "13:52:09 app: Watch not reachable, acknowledgment not sent",
                                       "13:53:09 app: Watch not reachable, acknowledgment not sent"])
        self.assertIn("dropped 3 replies", res["reason"])
        self.assertIn("which alone is no drop", res["reason"])

    def test_dropped_replies_without_any_up_are_not_never(self):
        lines = [trio("13:51:09", "Watch not reachable, acknowledgment not sent"),
                 trio("13:52:09", "Watch not reachable, acknowledgment not sent")]
        self.assertEqual(WL.decide(events(lines))["state"], WL.UNKNOWN)

    def test_loop_logs_nothing_so_its_log_gives_no_events(self):
        self.assertEqual(events(WORKING_THEN_LOST, app="loop"), [])

    def test_loop_from_wcd(self):
        bundle = "com.ABCDE12345.loopkit.Loop"
        wcd = [{"t": "2026-11-29 13:50:05.123456-0500", "process": "wcd",
                "msg": f'iOSApplicationsWithWatchAppInstalled: {{(\n    "{bundle}"\n)}}'},
               {"t": "2026-11-29 14:10:00.000000-0500", "process": "wcd", "msg": "iOSApplicationsWithWatchAppInstalled: {()}"}]
        res = WL.decide(WL.wcd_events(wcd, bundle))
        self.assertEqual(res["state"], WL.LOST)
        self.assertEqual(res["lost_at"][11:19], "14:10:00")
        self.assertIn("wcd no longer listed the app", res["reason"])
        self.assertEqual(WL.decide(WL.wcd_events(wcd[1:], bundle))["state"], WL.NEVER)
        # another app's Watch app (Trio's, on the phone Loop shares with it) does not link Loop's
        trio_only = [{**wcd[0], "msg": 'iOSApplicationsWithWatchAppInstalled: {( "org.nightscout..trio" )}'}]
        self.assertEqual(WL.wcd_events(trio_only, bundle)[0].kind, WL.GONE)
        # a simulator build's bundle id can lack the team; wcd's and the build's are the same app
        self.assertEqual(WL.wcd_events(trio_only, "org.nightscout.ABCDE12345.trio")[0].kind, WL.UP)

    def test_pair_snapshots(self):
        start = {"t": "2026-11-29T13:50:00-05:00", "state": "(active, connected)", "connected": True, "booted": True,
                 "watch_app_installed": True, "pair_key": "a"}
        gone = {**start, "t": "2026-11-29T14:30:00-05:00", "watch_app_installed": False}
        res = WL.decide(WL.pair_events(start, gone))
        self.assertEqual(res["state"], WL.LOST, "for an app that logs nothing, the pair at the start counts as up")
        self.assertIn("no longer installed on the watch", res["reason"])
        unknown = {**start, "t": "2026-11-29T14:30:00-05:00", "watch_app_installed": None}
        self.assertEqual(WL.decide(WL.pair_events(start, unknown))["state"], WL.OK, "unread is not gone")
        shut = {**start, "t": "2026-11-29T14:30:00-05:00", "state": "(active, disconnected)", "connected": False,
                "booted": False}
        self.assertEqual(WL.decide(WL.pair_events(start, shut))["state"], WL.OK, "a shut-down pair is disconnected")
        # simctl kept showing the pair connected through the HANDOFF issue: the app's word wins
        res = WL.decide(WL.pair_events(start, {**start, "t": "2026-11-29T14:30:00-05:00"}) + events(NEVER_PAIRED))
        self.assertEqual(res["state"], WL.NEVER)

    def test_no_evidence_is_unknown(self):
        self.assertEqual(WL.decide([])["state"], WL.UNKNOWN)


class Redaction(unittest.TestCase):
    PHONE, WATCH, PAIR = ("164A8A89-4516-4D8B-93E9-1DD719D95700", "2057E8AA-7829-4405-BBCC-5839DFD418A6",
                          "C0C72E83-60D9-4563-9193-5B885F1B5D19")

    def red(self):
        return WL.Redactor({self.PHONE: "<phone-udid>", self.WATCH: "<watch-udid>", self.PAIR: "<pair-id>",
                            "TrioHarness (Apple Watch Series 11 (46mm))": "<phone>",
                            "TrioHarnessWatch (Apple Watch Series 11 (46mm))": "<watch>"})

    def test_the_pairs_identifiers_become_labels(self):
        r = self.red()
        out = r(f"Paired Device Information: 'TrioHarnessWatch (Apple Watch Series 11 (46mm))' {self.WATCH.lower()} "
                f"phone {self.PHONE} pair {self.PAIR} on TrioHarness (Apple Watch Series 11 (46mm))")
        self.assertEqual(out, "Paired Device Information: '<watch>' <watch-udid> phone <phone-udid> pair <pair-id> on <phone>")

    def test_other_uuids_are_numbered_consistently(self):
        r = self.red()
        a, b = "11111111-2222-3333-4444-555555555555", "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
        out = r(f"pairingID: {a}, pairedDevicesPairingIDs: {{( {b}, {a.lower()} )}}")
        self.assertEqual(out, "pairingID: <uuid-1>, pairedDevicesPairingIDs: {( <uuid-2>, <uuid-1> )}")

    def test_people_and_secrets(self):
        r = self.red()
        cases = {
            "account someone.else@icloud.com signed in": "account <email> signed in",
            "IDS destination mailto:someone@example.com and tel:+15551234567": "IDS destination mailto:<redacted> and tel:<redacted>",
            "pushToken: <8a9b0c1d 2e3f4a5b 6c7d8e9f 0a1b2c3d 4e5f6a7b 8c9d0e1f>": "pushToken: <token>",
            "token=abcDEF1234567890xyz": "token=<token>",
            "device token 0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c4b5a6978": "device token <token>",
            "blob 0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c4b5a6978 end": "blob <hex> end",
            "data QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlqa2xtbm9w end": "data <data> end",
            "call +15551234567 now": "call <phone-number> now",
            "path /Users/someone/Library/Developer/CoreSimulator/Devices/x": "path ~/Library/Developer/CoreSimulator/Devices/x",
        }
        for raw, want in cases.items():
            self.assertEqual(r(raw), want, raw)

    def test_what_is_not_identifying_stays(self):
        r = self.red()
        line = ("2026-11-29 14:02:11.123456-0500 wcd[412] N com.apple.wcd:default: iOSApplicationsWithWatchAppInstalled: "
                '{( "org.nightscout.ABCDE12345.trio" )}, isPaired: YES, reachable: NO')
        self.assertEqual(r(line), line)

    def test_the_macs_name(self):
        r = WL.Redactor({})
        for host in WL._host_names():
            self.assertNotIn(host, r(f"connected to {host} over the simulator bridge"))


class Bounded(unittest.TestCase):
    def test_keeps_the_drop_when_capped(self):
        t0 = at("13:00:00")
        lines = [f"line {i:05d} " + "x" * 90 for i in range(5000)]
        times = [t0 + dt.timedelta(seconds=i) for i in range(5000)]
        out = WL.bounded(lines, times, t0 + dt.timedelta(seconds=2500), max_bytes=50_000)
        self.assertLess(sum(len(l) + 1 for l in out), 52_000)
        self.assertIn(lines[2500], out)
        self.assertIn(lines[0], out)
        self.assertIn(lines[-1], out)
        self.assertTrue(any("lines left out here" in l for l in out))
        self.assertEqual(WL.bounded(lines[:3], times[:3], None), lines[:3])


_spec = importlib.util.spec_from_file_location("summary", Path(__file__).resolve().parents[1] / "ci" / "summary.py")
SUMMARY = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SUMMARY)


class InTheRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run = Run(Path(self.tmp.name) / "run")
        self.run.meta_path.write_text(json.dumps({"name": "pr-1648-sim", "title": "Trio test: PR 1648 (simulator)",
                                                  "status": "passed", "app": "trio", "watch": True,
                                                  "created": "2026-11-29T13:45:00"}))
        self.run.log_step("watch-home", "Watch app on the paired watch simulator")
        from PIL import Image
        Image.new("RGB", (8, 16)).save(self.run.path / "screenshots" / "001-a.png")
        (self.run.path / "highlights.json").write_text(json.dumps(
            {"verdict": "works", "summary": "The override works.",
             "highlights": [{"screenshot": "screenshots/001-a.png", "caption": "the override"}]}))
        self.lost = WL.decide(events(WORKING_THEN_LOST))

    def tearDown(self):
        self.tmp.cleanup()

    def test_recorded_once(self):
        step = WL.record(self.run, self.lost)
        self.assertEqual(step["action"], WL.STEP_LOST)
        self.assertTrue(step["environment"])
        self.assertEqual(step["at"], self.lost["lost_at"])
        self.assertIsNone(WL.record(self.run, self.lost), "a second record adds no step")
        self.assertEqual([s["action"] for s in self.run.steps()].count(WL.STEP_LOST), 1)
        self.assertEqual(self.run.meta["watch_link"]["state"], WL.LOST)
        self.assertEqual(self.run.meta["status"], "passed", "the agent's own result is left as it is")

    def test_an_ok_link_records_no_step(self):
        self.assertIsNone(WL.record(self.run, WL.decide(events(ALL_FINE))))
        self.assertEqual(WL.environment_notes(self.run.meta, self.run.steps()), [])

    def test_notes_and_the_verdict(self):
        WL.record(self.run, self.lost)
        WL.record_blocked(self.run, "step 6: a bolus from the watch")
        notes = WL.environment_notes(self.run.meta, self.run.steps())
        self.assertIn("dropped at 14:02:11", notes[0])
        self.assertIn("not of the change under test", notes[0])
        self.assertIn("step 6: a bolus from the watch", notes[1])
        md, _ = render_markdown(self.run)
        self.assertIn("Environment problem", md)
        self.assertIn("Works as expected (for what ran", md)
        self.assertNotIn("#### ✅ Works as expected\n", md)

    def test_the_comment_names_the_gap(self):
        hl = self.run.path / "highlights.json"
        hl.write_text(json.dumps({**json.loads(hl.read_text()), "verdict": "partial", "gap": "bolus not tested"}))
        md, _ = render_markdown(self.run)
        self.assertIn("#### 🟡 Partly verified: bolus not tested\n", md)

    def test_the_verdict_label_follows_the_state(self):
        label = "✅ Works as expected"
        self.assertEqual(WL.qualify_verdict(label, self.run.meta, self.run.steps()), label)
        WL.record(self.run, self.lost)
        self.assertEqual(WL.qualify_verdict(label, self.run.meta, self.run.steps()),
                         "✅ Works as expected (for what ran: the phone–watch link dropped at 14:02:11, an environment problem)")
        with tempfile.TemporaryDirectory() as tmp:
            run = Run(Path(tmp) / "run")
            run.meta_path.write_text(json.dumps({"name": "x"}))
            WL.record(run, WL.decide(events(NEVER_PAIRED)))
            got = WL.qualify_verdict(label, run.meta, run.steps())
        self.assertEqual(got, "✅ Works as expected (for what ran: the phone and the watch were never linked, an "
                              "environment problem)")
        self.assertNotIn("dropped", got)

    def test_the_agents_record_stands_when_the_end_check_no_longer_sees_it(self):
        WL.record(self.run, self.lost)
        self.run.update_meta(watch_link={**WL.decide(events(ALL_FINE)), "by": "end-of-run"})
        self.assertIn("dropped at 14:02:11", WL.environment_notes(self.run.meta, self.run.steps())[0])

    def test_report_html(self):
        WL.record(self.run, self.lost)
        page = render_html(self.run).read_text()
        self.assertIn("Environment problem", page)
        self.assertIn("dropped at 14:02:11", page)
        self.assertIn("for what ran", page)

    def test_job_summary(self):
        WL.record(self.run, self.lost)
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            SUMMARY.main([str(self.run.path)])
        text = out.getvalue()
        self.assertIn("**Environment:** ⚠️", text)
        self.assertIn("### ⚠️ Environment problem", text)
        self.assertIn("Review: ✅ Works as expected (for what ran", text)

    def test_job_summary_without_a_problem(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            SUMMARY.main([str(self.run.path)])
        self.assertNotIn("Environment", out.getvalue())
        self.assertIn("Review: ✅ Works as expected\n", out.getvalue())


PHONE, WATCH, PAIR = Redaction.PHONE, Redaction.WATCH, Redaction.PAIR
PHONE_NAME, WATCH_NAME = "TrioHarness (Apple Watch Series 11 (46mm))", "TrioHarnessWatch (Apple Watch Series 11 (46mm))"
BUNDLE = "org.nightscout.ABCDE12345.trio"


class Collect(unittest.TestCase):
    """`watch evidence` (collect) with the simulators stubbed: what it writes, what it leaves out, what it records."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run = Run(Path(self.tmp.name) / "run")
        self.run.meta_path.write_text(json.dumps({"name": "pr-1648-sim", "status": "partial", "app": "trio",
                                                  "watch": True, "created": "2026-11-29T13:45:00",
                                                  "build": {"bundle_id": BUNDLE}}))
        d = self.run.path / WL.DIR_NAME
        d.mkdir()
        self.start = {"t": "2026-11-29T13:49:00-05:00", "state": "(active, connected)", "connected": True,
                      "booted": True, "phone_app_installed": True, "watch_app_installed": True, "pair_key": "k"}
        (d / "pair-start.json").write_text(json.dumps(self.start))
        self.predicates = {}

    def tearDown(self):
        self.tmp.cleanup()

    def log_show(self, udid, start, predicate, timeout=WL.LOG_TIMEOUT):
        side = "phone" if udid == PHONE else "watch"
        self.predicates[side] = predicate
        rows = [("2026-11-29 13:50:05.100000-0500", "wcd", f'iOSApplicationsWithWatchAppInstalled: {{( "{BUNDLE}" )}}'),
                ("2026-11-29 14:01:00.000000-0500", "ids_simd",
                 f"Received a message from a device ({WATCH}) that is not the actively paired device ({PAIR})."),
                ("2026-11-29 14:02:30.000000-0500", "nanoregistryd", f"Paired Device Information: '{WATCH_NAME}' "
                                                                     "account someone@icloud.com"),
                ("2026-11-29 14:03:00.000000-0500", "wcd", "iOSApplicationsWithWatchAppInstalled: {()}")]
        return [{"t": t, "process": proc, "pid": 7, "type": "N", "subsystem": "com.apple.wcd", "category": "default",
                 "msg": msg} for t, proc, msg in rows]

    def collect(self, app_text="\n".join(WORKING_THEN_LOST), booted="Booted"):
        pair = {"state": "(active, connected)", "phone": {"udid": PHONE, "name": PHONE_NAME, "state": booted},
                "watch": {"udid": WATCH, "name": WATCH_NAME, "state": booted}}
        end = {**self.start, "t": "2026-11-29T14:20:00-05:00"}
        names = {PHONE: "<phone-udid>", WATCH: "<watch-udid>", PAIR: "<pair-id>", PHONE_NAME: "<phone>",
                 WATCH_NAME: "<watch>"}
        with mock.patch.object(WL, "_pair_now", return_value=(WATCH, PHONE, PAIR, pair)), \
                mock.patch.object(WL, "pair_snapshot", return_value=end), \
                mock.patch.object(WL, "redaction_names", return_value=names), \
                mock.patch.object(WL, "_log_show", side_effect=self.log_show), \
                mock.patch.object(WL, "app_log_text", return_value=app_text), \
                mock.patch.dict(os.environ, {"TH_APP": "trio"}):
            return WL.collect(self.run)

    def test_saves_redacted_evidence_and_records_the_drop(self):
        res = self.collect()
        d = self.run.path / WL.DIR_NAME
        for f in ("phone-system.log", "watch-system.log", "pair-start.json", "pair-end.json", "app-watch-session.log",
                  "link.json"):
            self.assertTrue((d / f).is_file(), f)
            text = (d / f).read_text()
            for secret in (PHONE, WATCH, PAIR, PHONE_NAME, WATCH_NAME, "someone@icloud.com"):
                self.assertNotIn(secret, text, f)
        self.assertNotIn("missing", res)
        self.assertEqual(res["state"], WL.LOST)
        self.assertEqual(res["lost_at"][11:19], "14:02:11", "Trio's own line is the first sign")
        self.assertIn("wcd no longer listed the app", res["reason"])
        phone = (d / "phone-system.log").read_text()
        self.assertIn("ids_simd[7]", phone)
        self.assertIn("<watch-udid>", phone)
        self.assertIn('process IN {"wcd", "ids_simd", "nanoregistryd", "appconduitd", "pairedsyncd", "nanoappregistryd"}',
                      self.predicates["phone"])
        self.assertIn('process == "Trio" AND category IN', self.predicates["phone"])
        self.assertNotIn("Trio", self.predicates["watch"])
        session = (d / "app-watch-session.log").read_text()
        self.assertIn("Watch state skipped", session)
        self.assertIn("[Watch/Connectivity]", session, "the Watch app's own lines are evidence too")
        self.assertEqual([s["action"] for s in self.run.steps()], [WL.STEP_LOST])
        self.assertEqual(self.run.meta["watch_link"]["by"], "end-of-run")

    def test_missing_logs_are_noted_not_raised(self):
        res = self.collect(app_text=None, booted="Shutdown")
        self.assertTrue(any("not booted" in m for m in res["missing"]))
        self.assertFalse((self.run.path / WL.DIR_NAME / "phone-system.log").exists())
        self.assertTrue((self.run.path / WL.DIR_NAME / "link.json").is_file())

    def test_a_failing_log_show_is_noted(self):
        with mock.patch.object(self, "log_show", side_effect=WL_error("log show did not finish in 300 s")):
            res = self.collect()
        self.assertTrue(any("log show did not finish" in m for m in res["missing"]))
        self.assertEqual(res["state"], WL.LOST, "Trio's own lines still tell")


class Check(unittest.TestCase):
    """`watch status` / `watch link` (check): cheap, through the daemons, and Loop's only word is wcd's."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run = Run(Path(self.tmp.name) / "run")
        self.now = {"t": "2026-11-29T14:20:00-05:00", "state": "(active, connected)", "connected": True,
                    "booted": True, "watch_app_installed": True, "pair_key": "k"}

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, app, app_text=None, wcd=(), **kw):
        self.run.meta_path.write_text(json.dumps({"app": app, "watch": True, "created": "2026-11-29T13:45:00",
                                                  "build": {"bundle_id": BUNDLE}}))
        call = mock.Mock(return_value=list(wcd))
        with mock.patch.object(WL, "app_log_text", return_value=app_text), \
                mock.patch.object(WL, "pair_snapshot", return_value=self.now), \
                mock.patch.object(WL, "redaction_names", return_value={PHONE: "<phone-udid>"}), \
                mock.patch("harness.appdebug.call", call):
            return WL.check(self.run, **kw), call

    def test_trio_reads_its_own_log_only(self):
        res, call = self.check("trio", "\n".join(WORKING_THEN_LOST))
        self.assertEqual(res["state"], WL.LOST)
        call.assert_not_called()
        res, call = self.check("trio", "\n".join(ALL_FINE), system_log=True)
        self.assertEqual(res["state"], WL.OK)
        self.assertEqual(call.call_args.args[:2], ("sim", "oslog_entries"), "--system-log asks the sim daemon")

    def test_loop_asks_wcd(self):
        wcd = [{"t": "2026-11-29 13:50:05.000000-0500", "msg": f'iOSApplicationsWithWatchAppInstalled: {{( "{BUNDLE}" )}}'},
               {"t": "2026-11-29 14:10:00.000000-0500", "msg": "iOSApplicationsWithWatchAppInstalled: {()}"}]
        res, call = self.check("loop", None, wcd)
        self.assertEqual(call.call_args.args[2], "wcd")
        self.assertEqual((res["state"], res["lost_at"][11:19]), (WL.LOST, "14:10:00"))

    def test_a_failing_read_is_unknown_not_lost(self):
        self.run.meta_path.write_text(json.dumps({"app": "trio", "created": "2026-11-29T13:45:00",
                                                  "build": {"bundle_id": BUNDLE}}))
        from harness.util import HarnessError
        with mock.patch.object(WL, "app_log_text", side_effect=HarnessError("no daemon")), \
                mock.patch.object(WL, "pair_snapshot", return_value={**self.now, "watch_app_installed": None}), \
                mock.patch.object(WL, "redaction_names", return_value={}):
            res = WL.check(self.run)
        self.assertEqual(res["state"], WL.UNKNOWN)
        self.assertTrue(res["missing"])


class WatchStatus(unittest.TestCase):
    def status(self, agent: bool):
        from tests.support import th
        pairs = {PAIR: {"watch": {"udid": WATCH}, "phone": {"udid": PHONE}, "state": "(active, connected)"}}
        lost = WL.decide(events(WORKING_THEN_LOST))
        with mock.patch("harness.watch.current_pair", return_value=(WATCH, PHONE)), \
                mock.patch("harness.xcode.list_pairs", return_value=pairs), \
                mock.patch("harness.watch.model_name", return_value="Apple Watch Series 11 (46mm)"), \
                mock.patch("harness.watch.is_running", return_value=False), \
                mock.patch.object(WL, "check", return_value=lost), \
                mock.patch.dict(os.environ, {"TH_JOB_AGENT": "1"} if agent else {}):
            if not agent:
                os.environ.pop("TH_JOB_AGENT", None)
            return th("watch", "status")

    def test_a_job_agent_sees_the_link_and_no_udids(self):
        rc, out, _ = self.status(agent=True)
        self.assertEqual(rc, 0)
        self.assertIn("link: LOST at 14:02:11", out)
        self.assertNotIn(PHONE, out)
        self.assertNotIn(WATCH, out)
        self.assertIn("pair: Apple Watch Series 11 (46mm) (active, connected)", out)

    def test_at_a_terminal_the_udids_stay(self):
        rc, out, _ = self.status(agent=False)
        self.assertIn(PHONE, out)
        self.assertIn("link: LOST", out)


class EvidenceCommand(unittest.TestCase):
    def test_skips_runs_without_the_watch_or_that_never_launched_it(self):
        from tests.support import th
        with tempfile.TemporaryDirectory() as tmp:
            run = Run(Path(tmp) / "run")
            for meta, said in (({"watch": False}, "did not use the watch"),
                               ({"watch": True, "status": "failed"}, "failed before it launched the watch")):
                run.meta_path.write_text(json.dumps(meta))
                with mock.patch.object(WL, "collect") as collect, mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("TH_JOB_AGENT", None)
                    rc, out, _ = th("watch", "evidence", "--run", str(run.path))
                self.assertEqual(rc, 0)
                self.assertIn(said, out)
                collect.assert_not_called()


def WL_error(msg):
    from harness.util import HarnessError
    return HarnessError(msg)


if __name__ == "__main__":
    unittest.main()
