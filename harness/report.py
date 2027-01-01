"""Test-run bookkeeping and reporting.

A *run* is a directory under runs/ holding numbered screenshots, a step log
(steps.jsonl) and run.json metadata. From a run we can render:
  * report.html  – self-contained page with embedded screenshots (publish as a claude.ai Artifact)
  * a GitHub PR comment / description section with the screenshots attached inline (gh --attach)
"""
from __future__ import annotations

import base64
import datetime as dt
import html
import io
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .config import CONFIG, REPO_ROOT
from .util import HarnessError, log, now_slug, read_json, run, tmp_path, write_json
from .util import run as run_cmd  # post_to_pr's `run` parameter shadows run()

CURRENT = REPO_ROOT / "runs" / ".current"


class Run:
    def __init__(self, path: Path):
        # Always absolute: `th shot --run runs/<dir>` (relative) used to log screenshots as `runs/<dir>/screenshots/…`,
        # which the report then failed to find under the run and drew as empty black cards.
        self.path = Path(path).expanduser().resolve()
        self.shots = path / "screenshots"
        self.shots.mkdir(parents=True, exist_ok=True)
        self.meta_path = path / "run.json"
        self.steps_path = path / "steps.jsonl"

    @classmethod
    def new(cls, name: str, meta: dict | None = None) -> "Run":
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip("-") or "run"
        r = cls(CONFIG.runs_dir / f"{now_slug()}-{slug}")
        m = {"name": name, "created": dt.datetime.now().isoformat(timespec="seconds"), "status": "running"}
        m.update(meta or {})
        write_json(r.meta_path, m)
        CURRENT.parent.mkdir(parents=True, exist_ok=True)
        CURRENT.write_text(str(r.path))
        return r

    @classmethod
    def current(cls, path: str | None = None) -> "Run":
        # --run, then $TH_RUN (set by `th webui` for its agent, so another session's `run new` cannot redirect it),
        # then the shared runs/.current pointer.
        path = path or os.environ.get("TH_RUN")
        if path:
            return cls(Path(path).expanduser())
        if CURRENT.exists() and Path(CURRENT.read_text().strip()).exists():
            return cls(Path(CURRENT.read_text().strip()))
        raise HarnessError("no current run; create one with `th run new <name>` or pass --run DIR")

    @property
    def meta(self) -> dict:
        return read_json(self.meta_path, {})

    def update_meta(self, **kw) -> None:
        m = self.meta
        m.update(kw)
        write_json(self.meta_path, m)

    def steps(self) -> list[dict]:
        if not self.steps_path.exists():
            return []
        return [json.loads(l) for l in self.steps_path.read_text().splitlines() if l.strip()]

    def next_index(self) -> int:
        return len(list(self.shots.glob("*.png"))) + 1

    def shot_path(self, label: str) -> Path:
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", label).strip("-")[:60] or "shot"
        return self.shots / f"{self.next_index():03d}-{slug}.png"

    def log_step(self, action: str, note: str = "", screenshot: Path | None = None, **extra) -> dict:
        rec = {"t": dt.datetime.now().isoformat(timespec="seconds"), "action": action, "note": note}
        if screenshot:
            rec["screenshot"] = self.rel_shot(screenshot)
        rec.update(extra)
        with open(self.steps_path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        return rec

    def rel_shot(self, screenshot: Path | str) -> str:
        """Screenshot path as stored in steps.jsonl: relative to the run directory (`screenshots/001-x.png`)."""
        sp = Path(screenshot).expanduser()
        try:
            return str(sp.resolve().relative_to(self.path))
        except ValueError:
            return str(sp) if not sp.is_absolute() else f"screenshots/{sp.name}"

    def shot_file(self, step: dict) -> Path | None:
        """Resolve a step's screenshot to an existing file (run-relative, repo-relative or absolute), else None."""
        rel = step.get("screenshot")
        if not rel:
            return None
        for cand in (self.path / rel, REPO_ROOT / rel, Path(rel), self.shots / Path(rel).name):
            if cand.exists():
                return cand
        return None

    def finish(self, status: str, summary: str = "") -> None:
        self.update_meta(status=status, summary=summary, finished=dt.datetime.now().isoformat(timespec="seconds"))


# ---------------- HTML report -----------------

def _thumb_b64(png: Path, max_w: int = 640) -> str:
    from PIL import Image
    im = Image.open(png)
    if im.width > max_w:
        im = im.resize((max_w, int(im.height * max_w / im.width)))
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=80, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


# The words osaid-review shows for the same verdicts (its runs/models.py, VERDICT_LABELS); ci/summary.py has them too
VERDICT_LABEL = {"works": "✅ Works as expected", "partial": "🟡 Partly verified",
                 "broken": "❌ Not working as expected", "inconclusive": "⚠️ Inconclusive"}


def load_highlights(run: Run) -> dict | None:
    """The separate reviewer pass's verdict, prose and chosen screenshots (at most 10; ci/highlights.py), if any."""
    p = run.path / "highlights.json"
    try:
        doc = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    doc["highlights"] = [h for h in doc.get("highlights", []) if (run.path / h.get("screenshot", "")).is_file()]
    return doc if doc.get("summary") and doc["highlights"] else None


def _inline_md(text: str) -> str:
    text = html.escape(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", text)


def _md_to_html(md: str) -> str:
    """Just enough markdown for the reviewer's prose: paragraphs, "- " bullets, **bold**, `code`."""
    out = []
    for block in re.split(r"\n\s*\n", md.strip()):
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if lines and all(l.startswith(("- ", "* ")) for l in lines):
            out.append("<ul>" + "".join(f"<li>{_inline_md(l[2:])}</li>" for l in lines) + "</ul>")
        elif lines:
            out.append(f"<p>{_inline_md(' '.join(lines))}</p>")
    return "".join(out)


def environment_notes(run: Run) -> list[str]:
    """The run's environment problem (a lost phone–watch link: harness/watchlink.py), apart from the PR's verdict."""
    try:
        from .watchlink import environment_notes as notes
        return notes(run.meta, run.steps())
    except Exception as e:  # noqa: BLE001 - the report renders without it
        log(f"environment notes not read: {type(e).__name__}: {e}")
        return []


def _verdict_label(run: Run, hl: dict) -> str:
    if hl.get("verdict") not in VERDICT_LABEL:
        return "Highlights"
    label = VERDICT_LABEL[hl["verdict"]] + (f": {hl['gap']}" if hl.get("gap") else "")
    try:
        from .watchlink import qualify_verdict
        return qualify_verdict(label, run.meta, run.steps())
    except Exception as e:  # noqa: BLE001 - the report renders without it
        log(f"verdict label not qualified: {type(e).__name__}: {e}")
        return label


def _env_html(env: list[str]) -> str:
    if not env:
        return ""
    return ('<section class="env"><h2>⚠️ Environment problem (not the change under test)</h2><ul>'
            + "".join(f"<li>{_inline_md(n)}</li>" for n in env) + "</ul></section>")


def _highlights_html(run: Run, hl: dict) -> str:
    figs = "".join(
        f'<figure><div class="frame"><img src="{_thumb_b64(run.path / h["screenshot"])}" '
        f'alt="{html.escape(h.get("caption", ""))}"></div><figcaption><span>{html.escape(h.get("caption", ""))}</span>'
        f'</figcaption></figure>'
        for h in hl["highlights"])
    return (f'<section class="highlights"><h2>{html.escape(_verdict_label(run, hl))}</h2>'
            f'<div class="prose">{_md_to_html(hl["summary"])}</div><div class="hl-grid">{figs}</div></section>'
            '<div class="spacer"></div><hr><div class="spacer"></div><h2>All steps</h2>')


def _app_name(meta: dict) -> str:
    """The app the run tested (run.json's "app", else its build's; runs before Loop support are Trio's)."""
    from . import apps
    build = meta.get("build") if isinstance(meta.get("build"), dict) else {}
    return apps.get(meta.get("app") or build.get("app") or "trio").name


def render_html(run: Run, out: Path | None = None) -> Path:
    meta = run.meta
    steps = run.steps()
    hide_a, hide_b = _hidden_range(run)
    app_name = _app_name(meta)
    title = meta.get("title") or f"{app_name} test: {meta.get('name','run')}"
    build = meta.get("build", {})
    git = build.get("git", {}) if isinstance(build, dict) else {}
    status = meta.get("status", "running")
    color = {"passed": "#1a7f37", "failed": "#cf222e"}.get(status, "#9a6700")
    env = environment_notes(run)
    cards = []
    for i, s in enumerate(steps):
        prov = ' class="provisioning"' if hide_a <= i < hide_b else ""
        caption = (f'<figcaption><b>{html.escape(s.get("action",""))}</b><span>{html.escape(s.get("note",""))}</span>'
                   f'<time>{html.escape(s.get("t","")[11:19])}</time></figcaption>')
        if (shot := run.shot_file(s)) is not None:
            img = f'<img src="{_thumb_b64(shot)}" alt="{html.escape(s.get("note",""))}" loading="lazy">'
            cards.append(f'<figure{prov}><div class="frame">{img}</div>{caption}</figure>')
        else:
            # Notes and other steps without a screenshot: text only, no empty phone frame.
            cls = "note provisioning" if prov else "note"
            cards.append(f'<figure class="{cls}">{caption}</figure>')
    facts = [
        ("App", app_name),
        ("Target", meta.get("target", build.get("target", "?"))),
        ("Branch / PR", git.get("pr") or git.get("branch") or "in-place checkout"),
        ("Commit", f"{git.get('sha','?')} {git.get('describe','')}"),
        ("Xcode", build.get("xcode", "?")),
        ("Bundle", build.get("bundle_id", "?")),
        ("Started", meta.get("created", "?")),
    ]
    if git.get("submodule_overrides"):
        facts.append(("Submodules", "; ".join(f"{o['name']} @ {o['ref']}" for o in git["submodule_overrides"])))
    if git.get("cherry_picks") or git.get("submodule_cherry_picks"):
        facts.append(("Cherry-picked", "; ".join(f"{c.get('submodule') or app_name}: {c['what']} ({c['applied']} commits)"
                                                 for c in (git.get("cherry_picks") or []) + (git.get("submodule_cherry_picks") or []))))
    if hide_b > hide_a:
        facts.append(("Setup", f"{hide_b - hide_a} simulated CGM and pump provisioning steps, collapsed under All steps"))
    if env:
        from .watchlink import environment_headline
        facts.append(("Environment", f"⚠️ {environment_headline(meta, steps) or 'a problem'}: not the change under "
                                     "test (the box below)"))
    fact_html = "".join(f"<dt>{html.escape(k)}</dt><dd>{html.escape(str(v))}</dd>" for k, v in facts)
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
:root{{--bg:#fff;--fg:#1f2328;--muted:#656d76;--card:#f6f8fa;--line:#d0d7de;--accent:{color};--warn:#9a6700;--warnbg:#fff8c5}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#0d1117;--fg:#e6edf3;--muted:#8d96a0;--card:#161b22;--line:#30363d;--warn:#d29922;--warnbg:#272115}}}}
:root[data-theme="dark"]{{--bg:#0d1117;--fg:#e6edf3;--muted:#8d96a0;--card:#161b22;--line:#30363d;--warn:#d29922;--warnbg:#272115}}
body{{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:15px/1.45 -apple-system,system-ui,sans-serif}}
main{{max-width:1100px;margin:0 auto}}
h1{{font-size:22px;margin:0 0 4px}} .status{{display:inline-block;padding:2px 10px;border-radius:999px;background:var(--accent);color:#fff;font-size:13px;font-weight:600;text-transform:uppercase}}
dl{{display:grid;grid-template-columns:max-content 1fr;gap:4px 16px;margin:16px 0;padding:12px 16px;background:var(--card);border:1px solid var(--line);border-radius:8px}}
dt{{color:var(--muted)}} dd{{margin:0;word-break:break-word}}
.summary{{margin:0 0 16px;white-space:pre-wrap}}
.env{{margin:0 0 16px;padding:10px 16px;background:var(--warnbg);border:1px solid var(--warn);border-radius:8px}}
.env h2{{font-size:16px;margin:0 0 6px;color:var(--warn)}} .env ul{{margin:0;padding-left:20px}} .env code{{font-size:13px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(110px,1fr));gap:10px}}
.grid figcaption{{font-size:11px;padding:6px 7px}}
.highlights h2{{font-size:19px;margin:8px 0}} .prose p,.prose ul{{margin:0 0 10px}} .prose code{{font-size:13px}}
.hl-grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:16px;margin-top:12px}}
.spacer{{height:24px}} hr{{border:0;border-top:1px solid var(--line);margin:0}} h2{{font-size:17px}}
figure{{margin:0;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;display:flex;flex-direction:column}}
.frame{{aspect-ratio:9/19.5;background:#000;display:flex;align-items:center;justify-content:center}}
.frame img{{width:100%;height:100%;object-fit:contain}}
figure.note{{align-self:start;border-left:3px solid var(--line)}}
.toggle{{margin:0 6px 12px 0}} label[for=show-prov]{{font-size:13px;color:var(--muted);cursor:pointer}}
#show-prov:not(:checked) ~ .grid .provisioning{{display:none}}
figcaption{{padding:8px 10px;font-size:13px;display:flex;flex-direction:column;gap:2px}} figcaption span{{color:var(--muted)}} time{{color:var(--muted);font-size:11px}}
</style></head><body><main>
<h1>{html.escape(title)}</h1><span class="status">{html.escape(status)}</span>
<dl>{fact_html}</dl>
<p class="summary">{html.escape(meta.get('summary',''))}</p>
{_env_html(env)}
{_highlights_html(run, hl) if (hl := load_highlights(run)) else ''}
{'<input type="checkbox" id="show-prov" class="toggle"><label for="show-prov">Show provisioning steps (' + str(hide_b - hide_a) + ')</label>' if hide_b > hide_a else ''}
<section class="grid">{''.join(cards)}</section>
<p style="color:var(--muted);font-size:12px;margin-top:24px">Generated by trio-test-harness. Screenshots use {html.escape(app_name)}'s simulator CGM/pump; no real patient data.</p>
</main></body></html>"""
    out = out or (run.path / "report.html")
    out.write_text(page)
    log(f"wrote {out} ({out.stat().st_size // 1024} KB)")
    return out


# ---------------- GitHub PR reporting -----------------
# Screenshots are uploaded *into* the comment with `gh pr comment --attach` (gh ≥ 2.99): each `![alt](./path.png)`
# reference in the body is rewritten to the uploaded asset URL. No side repo, no external hosting.



def _gh(args: list[str], **kw) -> str:
    return run(["gh", *args], **kw).stdout


def _hidden_range(run: Run) -> tuple[int, int]:
    meta = run.meta
    if meta.get("hidden_steps"):
        a, b = meta["hidden_steps"]
        return int(a), int(b)
    return 0, int(meta.get("setup_steps") or 0)   # runs recorded before hidden_steps: a leading count


def shown_steps(run: Run) -> list[dict]:
    """The steps a report shows: all of them, minus the fake CGM/pump setup when the run asked to hide it.

    `trio-test-e2e --hide-setup-screenshots` records meta["hidden_steps"] = [first, end), the steps the fake
    CGM/pump setup produced once it had succeeded. Only those are left out of reports; the screenshots stay in
    the run directory.
    """
    a, b = _hidden_range(run)
    return [s for i, s in enumerate(run.steps()) if not a <= i < b]


def setup_note(run: Run) -> str | None:
    a, b = _hidden_range(run)
    # with an emulated pod the same range holds the pod's pairing (pipeline.pair_pod)
    what = "fake CGM + pod pairing" if (run.meta.get("pump") or {}).get("kind") == "pod" else "Glucose Simulator + Pump Simulator"
    what = {"libre3": "Libre 3 pairing + pump", "g7": "Dexcom G7 pairing + pump"}.get(
        (run.meta.get("cgm") or {}).get("kind"), what)
    return (f"{b - a} {what} setup steps are not shown; "
            "their screenshots are in the run artifact.") if b > a else None


def render_markdown(run: Run, *, columns: int = 3, max_shots: int | None = None,
                    artifact_url: str | None = None) -> tuple[str, list[Path]]:
    """Comment body (relative image paths) + the files to attach, in order."""
    meta = run.meta
    build = meta.get("build", {})
    git = build.get("git", {})
    status = meta.get("status", "running")
    icon = {"passed": "✅", "failed": "❌"}.get(status, "🟡")
    app_name = _app_name(meta)
    lines = [f"### {icon} {app_name} test run: {meta.get('name','')}", ""]
    lines.append(f"- **Target:** {meta.get('mode') or meta.get('target', build.get('target','?'))}  ")
    lines.append(f"- **Commit:** `{git.get('sha','?')}` {git.get('describe','')}  ")
    if git.get("trio_branch"):
        lines.append(f"- **{'LoopWorkspace' if app_name == 'Loop' else app_name} branch:** `{git['trio_branch']}`  ")
    picks = (git.get("cherry_picks") or []) + (git.get("submodule_cherry_picks") or [])
    if picks:
        lines.append("- **Cherry-picked:** " + "; ".join(
            f"{c.get('submodule') or app_name}: {c['what']} ({c['applied']} commit{'s' if c['applied'] != 1 else ''})"
            for c in picks) + "  ")
    if git.get("submodule_overrides"):
        lines.append("- **Submodules:** " + "; ".join(f"`{o['name']}` @ `{o['ref']}`" for o in git["submodule_overrides"]) + "  ")
    lines.append(f"- **Xcode:** {build.get('xcode','?')} · **Result:** {status}")
    if artifact_url:
        lines.append(f"- **Full report:** {artifact_url}")
    if meta.get("summary"):
        lines += ["", meta["summary"]]
    env = environment_notes(run)
    if env:
        # apart from the verdict: what the test environment kept from running (harness/watchlink.py)
        lines += ["", "> [!WARNING]", "> **Environment problem (not the change under test).** " + env[0]]
        for n in env[1:]:
            lines += [">", f"> {n}"]
    files: list[Path] = []
    hl = load_highlights(run)
    if hl:
        # The reviewer's pick: verdict, prose and the relevant screenshots; everything else stays in the run's report.
        lines += ["", f"#### {_verdict_label(run, hl)}", "", hl["summary"], ""]
        cells = []
        for h in hl["highlights"]:
            shot = run.path / h["screenshot"]
            files.append(shot)
            cap = html.escape(h.get("caption", ""))
            cells.append(f"![{cap}](./{h['screenshot']})<br><sub>{cap}</sub>")
        cols = min(columns, len(cells))
        lines += ["| " + " | ".join([" "] * cols) + " |", "|" + "---|" * cols]
        for i in range(0, len(cells), cols):
            row = cells[i:i + cols] + [" "] * (cols - len(cells[i:i + cols]))
            lines.append("| " + " | ".join(row) + " |")
        total = len([st for st in shown_steps(run) if st.get("screenshot")])
        where = f" in the [full report]({artifact_url})" if artifact_url else " in the run's report"
        lines += ["", f"<sub>{len(cells)} of {total} screenshots chosen by a separate review pass; all steps are{where}.</sub>"]
        return "\n".join(lines), files
    # No review for this run (no agent, or the review failed): the comment carries only the run's result and
    # summary. Screenshots in a PR comment are only ever the review's picks; everything is in the full report.
    where = f"the [full report]({artifact_url})" if artifact_url else "the run's report"
    lines += ["", f"<sub>No screenshot review for this run; all steps and screenshots are in {where}.</sub>"]
    return "\n".join(lines), files


def authored_markdown(run: Run, body: str) -> tuple[str, list[Path]]:
    """A comment written for the run, and the screenshots its ![...](./screenshots/...) images name, in order."""
    files: list[Path] = []
    for rel in re.findall(r"!\[[^\]]*\]\(\./(screenshots/[^)\s]+)\)", body):
        f = run.path / rel
        if not f.is_file():
            raise HarnessError(f"the comment shows {rel}, which {run.path} does not have")
        if f not in files:
            files.append(f)
    return body, files


def upload_assets(files: list[Path], token: str, repo: str) -> dict[Path, str]:
    """Upload images as GitHub comment attachments (user-attachments) with a user token.

    GitHub accepts these uploads only from user tokens, not App tokens, so CI uploads with the user's
    fine-grained PAT (scoped to `repo`) and posts the comment itself as the App. The assets belong to
    `repo`: they display for viewers who can read that repo. Returns {file: asset URL}.
    """
    import mimetypes
    import requests
    hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    r = requests.get(f"https://api.github.com/repos/{repo}", headers=hdrs, timeout=30)
    if r.status_code != 200:
        raise HarnessError(f"upload token cannot read {repo}: HTTP {r.status_code}")
    repo_id = r.json()["id"]
    urls: dict[Path, str] = {}
    for f in files:
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        with open(f, "rb") as fh:
            up = requests.post("https://uploads.github.com/user-attachments/assets",
                               params={"name": f.name, "content_type": ctype, "repository_id": repo_id},
                               headers={**hdrs, "Content-Type": "application/octet-stream"}, data=fh, timeout=120)
        if up.status_code >= 300 or not up.json().get("url"):
            raise HarnessError(f"uploading {f.name} failed: HTTP {up.status_code} {up.text[:200]}")
        urls[f] = up.json()["url"]
    return urls


def _with_uploaded_images(md: str, run: Run, urls: dict[Path, str]) -> str:
    for f, url in urls.items():
        md = md.replace(f"(./{f.relative_to(run.path)})", f"({url})")
    return md


def _without_images(md: str, artifact_url: str | None) -> str:
    """The comment body without its ![...](./screenshots/...) images; each cell keeps its caption."""
    text = re.sub(r"!\[[^\]]*\]\(\./screenshots/[^)]+\)(<br>)?", "", md).replace("<summary>Screenshots", "<summary>Steps")
    where = f"the run's artifact ({artifact_url})" if artifact_url else "the run's report"
    return text + f"\n\n_Screenshots could not be attached with this token; they are in {where}._\n"


def comment_markdown(run: Run, *, columns: int = 3, max_shots: int | None = None, artifact_url: str | None = None,
                     body: str | None = None) -> tuple[str, list[Path], dict[Path, str]]:
    """The comment's markdown (images at their ./screenshots/ paths), its screenshots, and those uploaded as GitHub
    attachments where TH_UPLOAD_TOKEN allows ({file: URL}; empty when there is no token or the upload failed)."""
    md, files = (authored_markdown(run, body) if body is not None
                 else render_markdown(run, columns=columns, max_shots=max_shots, artifact_url=artifact_url))
    urls: dict[Path, str] = {}
    token, repo = CONFIG.get("TH_UPLOAD_TOKEN"), CONFIG.get("TH_UPLOAD_REPO")
    if token and repo and files:
        try:
            urls = upload_assets(files, token, repo)
        except HarnessError as e:
            log(f"screenshot upload failed ({e})")
    return md, files, urls


def write_comment_file(run: Run, md: str, files: list[Path], urls: dict[Path, str],
                       artifact_url: str | None = None) -> Path:
    """run/comment.md, attached to every CI run as its own file, whether a comment was asked for, posted, failed or
    skipped: the comment's markdown with each screenshot at its uploaded URL, or at its path in the run's artifact."""
    text = _with_uploaded_images(md, run, urls)
    if any(f not in urls for f in files):
        where = f"the run's artifact ({artifact_url})" if artifact_url else "the run's artifact"
        text += f"\n\n_The screenshots could not be uploaded; their `./screenshots/` paths are in {where}._\n"
    path = run.path / "comment.md"
    path.write_text(text)
    return path


# In every comment the harness posts, so a later one can find it (`hide_earlier_comments`). Comments from before the
# marker are found by the visible footer they ended with, which comments no longer carry.
COMMENT_MARKER = "<!-- trio-test-harness comment -->"
COMMENT_FOOTER = "Posted by trio-test-harness"
_COMMENTS_QUERY = """query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    comments(first: 100, after: $after) {
      nodes { id url isMinimized body author { login } }
      pageInfo { hasNextPage endCursor } } } } }"""
_MINIMIZE = """mutation($id: ID!) { minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) {
  minimizedComment { isMinimized } } }"""


def _pr_comments(owner: str, name: str, number: int) -> list[dict]:
    comments: list[dict] = []
    after = None
    while True:
        args = ["gh", "api", "graphql", "-f", f"query={_COMMENTS_QUERY}", "-F", f"owner={owner}",
                "-F", f"name={name}", "-F", f"number={number}"] + (["-F", f"after={after}"] if after else [])
        page = json.loads(run_cmd(args, quiet=True, timeout=120).stdout)["data"]["repository"]["pullRequest"]["comments"]
        comments += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return comments
        after = page["pageInfo"]["endCursor"]


def hide_earlier_comments(slug: str, number: int, posted_url: str, *, attempts: int = 3) -> int:
    """Hides the harness's earlier comments on the PR as outdated, with GitHub's own Hide (minimizeComment), once
    the API shows the new one posted: found by its URL, with its author and COMMENT_MARKER (read again a few times if
    it does not show yet; nothing is hidden if it never does). Hidden are those by the same author that carry the
    marker or the footer. Their text is left as it is. Returns how many it hid; a failure is only logged, since the
    new comment is already up."""
    import time
    owner, name = slug.split("/")
    new, comments = None, []
    for attempt in range(attempts):
        if attempt:
            time.sleep(2 * attempt)
        try:
            comments = _pr_comments(owner, name, number)
        except (HarnessError, ValueError, KeyError, TypeError) as e:
            log(f"could not list {slug}#{number}'s comments to hide the earlier ones: {e}")
            continue
        new = next((c for c in comments if c.get("url") == posted_url and c.get("author")
                    and COMMENT_MARKER in (c.get("body") or "")), None)
        if new:
            break
    if not new:
        log(f"the new comment ({posted_url or 'no URL'}) did not show on {slug}#{number}; earlier ones left as they are")
        return 0
    hidden = 0
    for c in comments:
        if (c is new or c.get("isMinimized") or (c.get("author") or {}).get("login") != new["author"]["login"]
                or not (COMMENT_MARKER in (c.get("body") or "") or COMMENT_FOOTER in (c.get("body") or ""))):
            continue
        try:
            run_cmd(["gh", "api", "graphql", "-f", f"query={_MINIMIZE}", "-F", f"id={c['id']}"], quiet=True, timeout=60)
            hidden += 1
        except HarnessError as e:
            log(f"could not hide {c.get('url')} as outdated: {e}")
    if hidden:
        log(f"hid {hidden} earlier trio-test-harness comment(s) on {slug}#{number} as outdated")
    return hidden


def post_to_pr(run: Run, pr: str, *, mode: str = "comment", repo: str | None = None,
               columns: int = 3, max_shots: int | None = None, artifact_url: str | None = None,
               body: str | None = None) -> str:
    """Comment on (or append to the description of) a PR with the run's screenshots attached inline.

    `body` replaces the generated summary with a comment written for the run. run/comment.md is written before
    anything is posted (`write_comment_file`).
    """
    from .build import resolve_pr
    md, files, urls = comment_markdown(run, columns=columns, max_shots=max_shots, artifact_url=artifact_url,
                                       body=body)
    if mode == "comment" and COMMENT_MARKER not in md:
        md = md.rstrip("\n") + "\n\n" + COMMENT_MARKER + "\n"
    write_comment_file(run, md, files, urls, artifact_url)
    slug, num = resolve_pr(pr) if not repo else (repo, int(pr))
    body = tmp_path("comment-posted.md")
    body.write_text(md)
    attach = []
    for f in files:
        rel = f.relative_to(run.path)
        attach += ["--attach", f"./{rel}"]
    if mode == "comment":
        if CONFIG.get("TH_UPLOAD_TOKEN") and CONFIG.get("TH_UPLOAD_REPO") and files:
            # CI: the images went up with a user token scoped to the upload repo, and the comment itself is posted
            # with whatever GH_TOKEN is (the App), so the App is the visible author. Only readers of that repo can
            # see them, so a PR elsewhere gets captions only (TH_COMMENT_INLINE_IMAGES=0).
            if urls and CONFIG.bool("TH_COMMENT_INLINE_IMAGES"):
                body.write_text(_with_uploaded_images(md, run, urls))
            else:
                log("posting without inline screenshots" + ("" if urls else " (their upload failed)"))
                body.write_text(_without_images(md, artifact_url))
                files = []
            attach = []
        try:
            out = run_cmd(["gh", "pr", "comment", str(num), "--repo", slug, "--body-file", str(body), *attach],
                          cwd=run.path, timeout=900).stdout
        except HarnessError as e:
            # gh uploads --attach files as the signed-in user; a GitHub App token (CI) cannot, so post
            # the same comment with captions in place of the images.
            if "unsupported authentication type" not in str(e) or not attach:
                raise
            log("gh cannot attach files with this token; posting without inline screenshots")
            body.write_text(_without_images(md, artifact_url))
            out = run_cmd(["gh", "pr", "comment", str(num), "--repo", slug, "--body-file", str(body)],
                          cwd=run.path, timeout=300).stdout
            files = []
        log(f"commented on {slug}#{num} with {len(files)} screenshots attached")
        hide_earlier_comments(slug, num, out.strip().splitlines()[-1] if out.strip() else "")
        return out.strip()
    if mode == "description":
        marker = "<!-- trio-test-harness -->"
        current = json.loads(_gh(["pr", "view", str(num), "--repo", slug, "--json", "body"], quiet=True))["body"] or ""
        new_body = (current.split(marker)[0].rstrip() if marker in current else current.rstrip()) + f"\n\n{marker}\n{md}\n"
        body.write_text(new_body)
        run_cmd(["gh", "pr", "edit", str(num), "--repo", slug, "--body-file", str(body), *attach], cwd=run.path, timeout=900)
        log(f"updated description of {slug}#{num}")
        return f"https://github.com/{slug}/pull/{num}"
    raise HarnessError(f"unknown mode {mode}")
