## Nightscout beside the simulator

A real Nightscout {version} (cgm-remote-monitor, with its own MongoDB) runs next to the simulator for this run, and
started empty. {state}
So, in this run, what Trio uploads to Nightscout, what it does when an upload fails, and its Nightscout settings screens
can be tested. Every value in it is made up. These commands run inside your sandbox, through the harness daemon:
- `./trio-test-harness nightscout status`: its address, how many entries, treatments, device statuses and profiles it
  holds, the app's requests and how many failed, the failure in force. `--field holds.entries` gives one value.
- `nightscout entries --last 10`, `nightscout treatments`, `nightscout devicestatus`, `nightscout profile`: what it holds,
  newest first. `--json` gives the documents whole (`device`, `identifier`, `openaps` and so on), `--count` the number.
- `nightscout requests --last 20`: every request the API got, with its status and time. `--path entries`,
  `--method POST`, `--status failed`, `--since 300` select; `--bodies` shows what was sent, `--count` counts.
- `nightscout fail --status 503`, `nightscout fail --refuse`, `nightscout fail --delay 70`: make requests fail, until
  `nightscout fail --clear`, for a time (`--for 120`) or for a number of requests (`--count 2`); `--path entries` limits
  a status or a delay to the glucose uploads. `nightscout fail` alone says what is in force.
- `nightscout open`: a screenshot of Nightscout's own web page, with its glucose chart, in the simulator's Safari (the
  step `nightscout-page`), and back to Trio. `--stay` leaves Safari in front; `launch --resume` goes back.
- `nightscout connect`: connects Trio through Settings > Services > Nightscout and turns uploading on.
- `nightscout log --last 40`: Nightscout's own log.

Things to know:
- Compare the two sides: the app's readings are in `db query "select datetime(ZDATE+978307200,'unixepoch','localtime') t,
  ZGLUCOSE, ZISUPLOADEDTONS from ZGLUCOSESTORED order by ZDATE desc limit 10"` (times in the app's database count from
  2001), and the app's account of its uploads in `logs trio --grep "upload" --since 10m`.
- Nightscout stores a reading under its time and type. One uploaded twice is **one** entry in `nightscout entries` and
  **two** requests in `nightscout requests`, so look for duplicates in the requests.
- Trio uploads when something new is stored: a reading, a loop, a dose, a carb entry. It has no retry of its own: what
  failed to upload goes up with the next upload of its kind. After `nightscout fail --clear`, wait for the next glucose
  reading (up to 5 minutes) before you say that a missed entry did or did not arrive.
- Trio gives a request 60 seconds, so a delay under that is only slow, and one over it is a failure for Trio although
  Nightscout stores what was sent.
- "Allow Uploading to Nightscout" uploads the profile when it is turned on, and saving a therapy setting uploads it again.
- Trio sends a glucose reading about a minute after it is stored. On `dev` in December 2026, every upload carried the
  whole last 24 hours again (288 readings, in batches of 100) and `ZISUPLOADEDTONS` stayed 0 after it succeeded: that
  alone is not a finding about the change you are testing.
- Clear every failure you set before you finish.
- `nightscout start|stop` are refused here: nothing started in this sandbox could replace what the job started outside it.
