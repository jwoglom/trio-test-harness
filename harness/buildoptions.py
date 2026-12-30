"""`build_options`: the e2e job's rarely changed settings as one input, a JSON object (.github/workflows/e2e.yml).

    {}                                                              every default (blank means the same)
    {"xcode": "26.2", "sim_runtime": "iOS 26.3", "pod_ref": "my-branch"}

GitHub gives a workflow_dispatch form 25 inputs and Combined e2e has more settings than that. What says which machine
the test runs on, and which version of an emulator, goes in here; what says what is tested keeps an input of its own. A
new setting of that kind is a new entry in OPTIONS, not a new input. The workflows of one app and pump still have a
field for each of theirs and pack them into this one (ci/workflows.py).

An unknown key, a wrong type or a value that cannot be right is an error, so a typo ends the job in its first step
instead of testing with a default. Only the standard library here: ci/inputs.py runs before the job has a venv.
"""
from __future__ import annotations

import json
import re

XCODES = ("26.2", "27.0")               # what the workers have (home-infra macos-workers)
WATCH_SIZES = ("40mm", "41mm", "42mm", "44mm", "45mm", "46mm", "49mm")
REF = r"[\w./-]+"
NAME = r"[\w .()-]+"

# key -> (what it is, the pattern of its value, the job's default: blank leaves it to the harness)
OPTIONS: dict[str, tuple[str, str, str]] = {
    "xcode": ("Xcode version", r"\d+(?:\.\d+)+", "27.0"),
    "sim_device": ("simulator device", NAME, "iPhone 17"),
    "sim_runtime": ("simulator runtime, e.g. iOS 26.3; default: newest installed", NAME, ""),
    "watch_model": ("watch size when the watch is used", "|".join(WATCH_SIZES), ""),
    "faketandem_ref": ("faketandem branch, tag or commit", REF, ""),
    "pod_ref": ("LoopKit/pod branch or tag", REF, ""),
    "libre3sim_ref": ("LoopKit/libre3sim branch, tag or commit; default: the pinned one", REF, ""),
    "g7sim_ref": ("LoopKit/g7sim branch, tag or commit, for cgm=g7; default: the pinned one", REF, ""),
}
# An emulated CGM's ref -> the setting it is (harness/config.py). Set but blank would hide the pinned commit
SENSOR_REFS = {"libre3sim_ref": "TH_LIBRE3SIM_REF", "g7sim_ref": "TH_G7CGM_REF"}
# The emulator each ref is of: (input, whether that value runs it)
REF_OF = {
    "faketandem_ref": ("pump", lambda v: v == "faketandem"),
    "pod_ref": ("pump", lambda v: v.startswith("pod-")),
    "libre3sim_ref": ("cgm", lambda v: v == "libre3"),
    "g7sim_ref": ("cgm", lambda v: v == "g7"),
}


class BuildOptionsError(ValueError):
    pass


def parse(text: str | None, xcodes: tuple[str, ...] | None = None) -> dict[str, str]:
    """The options given, without the blank ones ("" and null mean the default; so does "default", the watch size's in
    the forms). `xcodes`: the versions to accept, any when None."""
    try:
        data = json.loads((text or "").strip() or "{}")
    except ValueError as e:
        raise BuildOptionsError(f"build_options is not JSON ({e}); use an object such as {{\"xcode\": \"26.2\"}}") from None
    if not isinstance(data, dict):
        raise BuildOptionsError("build_options: use a JSON object such as {\"xcode\": \"26.2\"}, not "
                                + ("an array" if isinstance(data, list) else repr(data)))
    unknown = [k for k in data if k not in OPTIONS]
    if unknown:
        raise BuildOptionsError(f"build_options: unknown {', '.join(map(repr, unknown))} (known: {', '.join(OPTIONS)})")
    out: dict[str, str] = {}
    for key, value in data.items():
        if key == "xcode" and isinstance(value, float):
            value = str(value)              # 26.2 without its quotes
        if value is None or value == "" or (key == "watch_model" and value == "default"):
            continue
        what, pattern, _ = OPTIONS[key]
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise BuildOptionsError(f"build_options: {key} {value!r} is not a {what}")
        if key == "xcode" and xcodes and value not in xcodes:
            raise BuildOptionsError(f"build_options: xcode {value!r}: the workers have {', '.join(xcodes)}")
        out[key] = value
    return out


def check_emulators(options: dict[str, str], pump: str, cgm: str) -> None:
    """An emulator's ref in a run without that emulator is a mistake, not something to ignore."""
    used = {"pump": pump or "simulator", "cgm": cgm or "simulator"}
    for key, (name, runs) in REF_OF.items():
        if key in options and not runs(used[name]):
            raise BuildOptionsError(f"build_options: {key} has no use with {name} {used[name]}")


def job_env(options: dict[str, str]) -> dict[str, str]:
    """The environment e2e.yml's later steps read them from, defaults filled in."""
    v = {key: options.get(key, default) for key, (_, _, default) in OPTIONS.items()}
    env = {"TH_XCODE_APP": f"/Applications/Xcode_{v['xcode']}.app", "TH_SIM_DEVICE": v["sim_device"],
           "TH_SIM_RUNTIME": v["sim_runtime"], "IN_WATCH_MODEL": v["watch_model"],
           "IN_FAKETANDEM_REF": v["faketandem_ref"], "IN_POD_REF": v["pod_ref"]}
    env.update({name: v[key] for key, name in SENSOR_REFS.items() if v[key]})
    return env
