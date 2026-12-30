"""Configuration: harness.env (repo root) + environment variables + defaults.

Every value can be overridden by an environment variable of the same name.
Never put secrets in the repo; harness.env is gitignored.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / "harness.env"


def daemon_socket(target: str) -> Path:
    """The harness daemon's Unix socket for a target. macOS caps a socket path at 104 bytes and a CI runner's checkout
    path alone is ~90 (`daemon-watch.sock` under runs/.tmp went over), so sockets live in a short directory per checkout
    under the real /tmp: the resolved path, since the agent sandbox's allowUnixSockets matches that (ci/claude-sandbox.py)."""
    import hashlib
    return Path(os.path.realpath("/tmp")) / f"th-{hashlib.sha1(str(REPO_ROOT).encode()).hexdigest()[:10]}" / f"{target}.sock"

DEFAULTS = {
    "TH_APP": "trio",                 # the app under test: trio | loop (harness/apps.py); --app on th / trio-test-e2e
    "TRIO_REPO": str(REPO_ROOT / "Trio"),        # Trio checkout the harness builds from (cloned on demand)
    "TH_TRIO_REFERENCE": str(REPO_ROOT.parent / "Trio"),  # existing local clone used to speed up that clone
    "TH_TRIO_ORIGIN": "",                        # owner/repo to clone Trio from; blank = the reference's origin, else nightscout/Trio
    "TH_TRIO_BASE_BRANCH": "dev",
    "LOOP_REPO": str(REPO_ROOT / "LoopWorkspace"),  # LoopWorkspace checkout for --app loop (cloned on demand)
    "TH_LOOP_REFERENCE": str(REPO_ROOT.parent / "LoopWorkspace"),
    "TH_LOOP_ORIGIN": "",                        # blank = the reference's origin, else LoopKit/LoopWorkspace
    "TH_LOOP_BASE_BRANCH": "feat/tandem-closed-beta",   # LoopKit/LoopWorkspace's branch with the TandemKit submodule
    "TH_GIT_MIRRORS": "",             # dir of <owner>/<repo>.git bare mirrors used as --reference for submodules
    "TH_WDA_PREBUILT": "",            # derivedData of a prebuilt WebDriverAgentRunner (Build/Products/*.xctestrun)                # Trio branch to test submodule PRs against when not derivable
    "TH_GIT_PROTOCOL": "ssh",         # GitHub git transport: ssh (key in ssh-agent) | https (auth via the gh CLI login)
    "TH_GIT_TOKEN": "",               # CI only (env, never a file): HTTPS token for GitHub; overrides TH_GIT_PROTOCOL
    "TH_UPLOAD_TOKEN": "",            # CI only (env): user token that uploads PR-comment screenshots
    "TH_UPLOAD_REPO": "",             # owner/repo those uploads belong to (who can see them)
    "TH_COMMENT_INLINE_IMAGES": "1",  # 0: the posted comment carries captions only; comment.md still links the uploads
    "TH_DEVELOPER_TEAM": "",          # Apple Team ID for device builds; blank = simulator-only
    "TH_SIM_TEAM_PLACEHOLDER": "TRIOSIMTST",  # fake team id used to form a valid bundle id on the simulator
    "TH_XCODE_APP": "",               # e.g. /Applications/Xcode-26.3.app; blank = auto-detect newest
    "TH_SIM_DEVICE": "iPhone 16",     # simulator device type name
    "TH_SIM_RUNTIME": "",             # e.g. "iOS 26.3"; blank = newest installed iOS runtime
    "TH_SIM_NAME": "TrioHarness",     # name of the dedicated simulator we create/boot
    "TH_WATCH_SIM_DEVICE": "Apple Watch Series 11 (46mm)",  # watch simulator paired with TH_SIM_NAME (`--target watch`)
    "TH_WATCH_SIM_RUNTIME": "",       # e.g. "watchOS 26.2"; blank = newest installed watchOS runtime
    "TH_WATCH_SIM_NAME": "TrioHarnessWatch",
    "TH_DEVICE_UDID": "",             # physical iPhone UDID; blank = the only connected device
    "TH_XCODE_DEVICE": "",            # iPhone for Xcode (devicectl) installs: UDID or name; blank = the only paired one on USB
    "TH_VNC_HOST": "localhost",       # TrollVNC host. localhost + TH_VNC_VIA_USB=1 => iproxy over USB
    "TH_VNC_PORT": "5901",
    "TH_VNC_LOCAL_PORT": "5901",      # local port iproxy listens on
    "TH_VNC_PASSWORD": "",
    "TH_VNC_VIA_USB": "1",
    "TH_VNC_RAW": "",                 # 1: ask TrollVNC for raw frames only (default: zlib, raw fallback)
    "TH_DEVICE_PASSCODE": "",         # phone passcode for `th device unlock` (put it in .env only; never commit)
    "TH_SSH_HOST": "",                # jailbroken phone SSH host; blank = TH_VNC_HOST
    "TH_SSH_USER": "mobile",
    "TH_SSH_PORT": "22",              # sshd port on the phone
    "TH_SSH_LOCAL_PORT": "2222",      # local port iproxy forwards to it when the phone is on USB (host blank/localhost)
    "TH_IPA_HTTP_PORT": "8765",       # local HTTP server used for TrollStore installs
    "TH_IPA_HTTP_HOST": "",           # IP/hostname the iPhone can reach; blank = auto (LAN IP)
    "TH_STABLE_MTIMES": "1",         # 0: leave file mtimes as git wrote them (every checkout then looks changed to Xcode)
    "TH_BUILD_LOG_STDOUT": "",        # 1: print every xcodebuild line too (it always goes to build/xcodebuild-<target>.log)
    "TH_WEBUI_HOST": "127.0.0.1",     # `th webui` bind address; 0.0.0.0 = reachable from other machines (token still required)
    "TH_WEBUI_PORT": "8787",
    "TH_FAKETANDEM_REPO": "jwoglom/faketandem",   # --pump faketandem: the Tandem pump emulator, built with Go from here
    "TH_FAKETANDEM_REF": "main",      # its branch, tag or sha (--faketandem-ref)
    "TH_FAKETANDEM_DIR": "",          # a local faketandem checkout to build instead
    "TH_FAKETANDEM_BIN": "",          # a faketandem binary to run instead of building one
    "TH_POD_REPO": "LoopKit/pod",     # --pump pod-dash|pod-o5: the Omnipod emulator, built with Go from here
    "TH_POD_REF": "main",             # its branch or tag (--pod-ref)
    "TH_POD_DIR": "",                 # a local pod checkout to build instead
    "TH_POD_BIN": "",                 # a pod binary to run instead of building one
    "TH_POD_SOCKET": "",              # the Unix socket the pod serves; blank = /tmp/impossible.sock, the one ImpossiBLE uses
    "TH_POD_O5DATA": "",              # an O5Data.swift to build into OmnipodKit for pod-o5 instead of generating one
    "TH_POD_ASSUME_SUPPORTED": "",    # 1: build for a pod although the checkout's OmnipodKit shows no ImpossiBLE support
    "TH_LIBRE3SIM_REPO": "LoopKit/libre3sim",     # --cgm libre3: the FreeStyle Libre 3 emulator, built with Go from here
    # its commit, pinned (libre3sim has no releases); a branch or tag works too
    "TH_LIBRE3SIM_REF": "4f0d4e56dc6df3523990dbbd8d4f03c90f8b74fa",
    "TH_LIBRE3SIM_DIR": "",           # a local libre3sim checkout to build instead
    "TH_LIBRE3SIM_BIN": "",           # a libre3sim binary to run instead of building one
    "TH_LIBRE3SIM_SOCKET": "",        # the Unix socket it serves; blank = one of this checkout's own
    "TH_LIBRE3_ASSUME_SUPPORTED": "", # 1: build for it although the checkout's LibreLoop shows no libre3sim support
    "TH_G7CGM_REPO": "LoopKit/g7sim", # --cgm g7: the Dexcom G7 emulator, built with Go from here
    # its commit, pinned (g7sim has no releases); a branch or tag works too
    "TH_G7CGM_REF": "e3eddfd71d25711691f57d2985510f4aceee3c2a",
    "TH_G7CGM_DIR": "",               # a local g7sim checkout to build instead
    "TH_G7CGM_BIN": "",               # a g7sim binary to run instead of building one
    "TH_G7CGM_SOCKET": "",            # the Unix socket it serves; blank = one of this checkout's own
    "TH_G7_ASSUME_SUPPORTED": "",     # 1: build for it although the checkout's G7SensorKit shows no pairing over ImpossiBLE
    "TH_G7SIM_REPO": "LoopKit/g7sim", # a pod's, not --cgm g7's: where its ImpossiBLE's pin and patches come from (simulator/build-impossible.sh)
    "TH_G7SIM_REF": "main",
    "TH_IMPOSSIBLE_DYLIB": "",        # a libImpossiBLE.dylib (iOS Simulator) to inject instead of building one
    "TH_NIGHTSCOUT_VERSION": "",      # --nightscout: the release of nightscout/cgm-remote-monitor; blank = the pinned one (harness/nightscout.py)
    "TH_NIGHTSCOUT_DIR": "",          # a built Nightscout checkout (`npm install` done) to run instead
    "TH_NIGHTSCOUT_MONGOD": "",       # a mongod binary to run instead of downloading the pinned one
    "TH_NIGHTSCOUT_CACHE": "",        # where both are kept once built; blank, or not writable = build/nightscout
    "TH_RUNS_DIR": str(REPO_ROOT / "runs"),
    "TH_DERIVED_DATA": str(Path.home() / "Library/Developer/Xcode/DerivedData/trio-test-harness"),
    "TH_BUILD_DIR": str(REPO_ROOT / "build"),
    "TH_TRIO_SCHEME": "Trio",
    "TH_TRIO_WORKSPACE": "Trio.xcworkspace",
    "TH_LOOP_DERIVED_DATA": str(Path.home() / "Library/Developer/Xcode/DerivedData/trio-test-harness-loop"),
    "TH_LOOP_SCHEME": "LoopWorkspace",
    "TH_LOOP_WORKSPACE": "LoopWorkspace.xcworkspace",
}


def _load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #", 1)[0].split("\t#", 1)[0].strip().strip('"').strip("'")
        out[k.strip()] = os.path.expanduser(v)
    return out


@dataclass
class Config:
    values: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls) -> "Config":
        vals = dict(DEFAULTS)
        vals.update(_load_env_file(ENV_FILE))
        vals.update(_load_env_file(REPO_ROOT / ".env"))   # optional overrides (also gitignored)
        for k in DEFAULTS:
            if k in os.environ:
                vals[k] = os.environ[k]
        return cls(vals)

    def __getattr__(self, item: str) -> str:
        key = item.upper()
        if key in self.values:
            return self.values[key]
        if "TH_" + key in self.values:
            return self.values["TH_" + key]
        raise AttributeError(item)

    def get(self, key: str, default: str = "") -> str:
        return self.values.get(key, default)

    def set(self, key: str, value: str) -> None:
        """Command-line override, for this process and the commands it starts (they read it from os.environ)."""
        self.values[key] = value
        os.environ[key] = value

    def bool(self, key: str) -> bool:
        return self.values.get(key, "").lower() in ("1", "true", "yes", "on")

    @property
    def trio_repo(self) -> Path:
        return Path(self.values["TRIO_REPO"]).expanduser()

    @property
    def runs_dir(self) -> Path:
        p = Path(self.values["TH_RUNS_DIR"]).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def build_dir(self) -> Path:
        p = Path(self.values["TH_BUILD_DIR"]).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p

    def team_for(self, target: str) -> str:
        """Team ID used in ConfigOverride.xcconfig for a build target ('sim' or 'device')."""
        if target == "device":
            return self.values["TH_DEVELOPER_TEAM"]
        return self.values["TH_DEVELOPER_TEAM"] or self.values["TH_SIM_TEAM_PLACEHOLDER"]

    def bundle_id(self, target: str) -> str:
        """The current app's bundle id for a build target (harness/apps.py)."""
        from . import apps
        return apps.current().bundle_id(self.team_for(target))


CONFIG = Config.load()
