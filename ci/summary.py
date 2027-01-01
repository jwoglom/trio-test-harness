"""Write the GitHub Actions job summary for a trio-test-e2e run (markdown on stdout).

    python ci/summary.py <run dir> [--agent-summary FILE] [--comment-note TEXT]

Screenshots cannot be shown inline in a job summary (they need a public URL), so the
summary lists the steps and points at the run's artifact for report.html.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ICON = {"passed": "✅", "failed": "❌", "partial": "⚠️", "running": "⏳"}
VERDICTS = {"works": "✅ Works as expected", "partial": "🟡 Partly verified", "broken": "❌ Not working as expected",
            "inconclusive": "⚠️ Inconclusive"}


def environment_notes(meta: dict, steps: list[dict]) -> list[str]:
    """The run's environment problem (a lost phone–watch link), from harness/watchlink.py: stdlib only, so this
    script still runs on the runner's own python3."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from harness.watchlink import environment_notes as notes
        return notes(meta, steps)
    except Exception as e:  # noqa: BLE001 - the summary is written without it
        wl = meta.get("watch_link") or {}
        if wl.get("state") in ("lost", "never"):
            return [f"The phone–watch link was {wl['state']}: {wl.get('reason', '')} (details not read: {e})."]
        return []


def headline(meta: dict, steps: list[dict]) -> str:
    try:
        from harness.watchlink import environment_headline
        return environment_headline(meta, steps) or "an environment problem"
    except Exception:  # noqa: BLE001
        return "the phone–watch link was lost"


def qualify(label: str, env: list[str], meta: dict, steps: list[dict]) -> str:
    try:
        from harness.watchlink import qualify_verdict
        return qualify_verdict(label, meta, steps)
    except Exception:  # noqa: BLE001
        return f"{label} (for what ran: an environment problem)" if env else label
# run.json's "app" (harness/apps.py); runs from before Loop support are Trio's
APP = {"trio": ("Trio", "Trio"), "loop": ("Loop", "LoopWorkspace")}


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("run_dir", nargs="?")
    p.add_argument("--agent-summary")
    p.add_argument("--comment-note")
    args = p.parse_args(argv)

    out = []
    run = Path(args.run_dir) if args.run_dir else None
    if not run or not (run / "run.json").exists():
        name = APP.get(os.environ.get("IN_APP") or "trio", APP["trio"])[0]
        out.append(f"## {name} e2e: no run was created\n\nThe job failed before the harness started a run; see the step logs.")
        print("\n".join(out))
        return 0

    meta = json.loads((run / "run.json").read_text())
    status = meta.get("status", "running")
    out.append(f"## {ICON.get(status, '')} {meta.get('title') or meta.get('name')}")
    out.append("")
    out.append(f"- **Status:** {status}" + (f": {meta['summary']}" if meta.get("summary") else ""))
    steps = []
    if (run / "steps.jsonl").exists():
        for line in (run / "steps.jsonl").read_text().splitlines():
            try:
                steps.append(json.loads(line))
            except ValueError:
                pass
    env = environment_notes(meta, steps)
    if env:
        # apart from the PR's verdict (harness/watchlink.py)
        out.append(f"- **Environment:** ⚠️ {headline(meta, steps)}: a failure of the test environment, not of the "
                   "change under test (below)")
    if meta.get("pr_url"):
        out.append(f"- **PR:** {meta['pr_url']}")
    build = meta.get("build") or {}
    git = build.get("git") or {}
    _, repo = APP.get(meta.get("app") or build.get("app") or "trio", APP["trio"])
    built = {repo: git.get("trio_branch") or git.get("branch"), "commit": git.get("sha"),
             "configuration": build.get("configuration"), "Xcode": build.get("xcode")}
    built = {k: v for k, v in built.items() if v}
    if built:
        out.append("- **Built:** " + ", ".join(f"{k} `{v}`" for k, v in built.items()))
    for c in (git.get("cherry_picks") or []) + (git.get("submodule_cherry_picks") or []):
        out.append(f"- **Cherry-picked onto {c.get('submodule') or repo}:** {c['what']} ({c['applied']} commit(s))")
    if git.get("packages_note"):
        out.append(f"- **Packages:** ⚠️ {git['packages_note']}")
    subs = git.get("submodules") or {}
    if isinstance(subs, dict) and subs:
        out.append("- **Submodules:** " + ", ".join(f"{k} `{str(v)[:12]}`" for k, v in sorted(subs.items())))

    if env:
        out += ["", "### ⚠️ Environment problem (not the change under test)", ""] + [f"- {n}" for n in env]
    if steps:
        out += ["", "| # | Time | Step | Note |", "|---|---|---|---|"]
        for i, s in enumerate(steps, 1):
            note = str(s.get("note", "")).replace("|", "\\|").replace("\n", " ")
            shot = " 📷" if s.get("screenshot") else ""
            out.append(f"| {i} | {str(s.get('t', ''))[11:19]} | {s.get('action', '')}{shot} | {note[:200]} |")

    hl_path = run / "highlights.json"
    if hl_path.exists():
        try:
            hl = json.loads(hl_path.read_text())
            label = "Highlights"
            if hl.get("verdict") in VERDICTS:
                label = VERDICTS[hl["verdict"]] + (f": {hl['gap']}" if hl.get("gap") else "")
                label = qualify(label, env, meta, steps)
            picks = ", ".join(h.get("screenshot", "").split("/")[-1] for h in hl.get("highlights", []))
            out += ["", f"### Review: {label}", "", hl.get("summary", ""), "", f"<sub>Chosen screenshots: {picks}</sub>"]
        except ValueError:
            pass
    if args.agent_summary and Path(args.agent_summary).exists():
        text = Path(args.agent_summary).read_text().strip()
        if text:
            out += ["", "### Agent findings", "", text]
    if args.comment_note:
        out += ["", f"**PR comment:** {args.comment_note}"]
    out += ["", "Screenshots and `report.html` are in this run's artifact (Summary ▸ Artifacts)."]
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
