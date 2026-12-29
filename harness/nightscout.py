"""A real Nightscout (https://github.com/nightscout/cgm-remote-monitor) beside the simulator, for the app to upload to.

`--nightscout` starts one before the app launches, and the smoke stage connects Trio to it through its own screens
(harness/flows/nightscout.py). Three processes, all on the loopback, on free ports:

  mongod           MongoDB's own server binary, a pinned version with a pinned checksum, with an empty database.
  Nightscout       a pinned release, built once per version with npm and kept in a cache (`cache_dir`), on plain HTTP.
  the proxy        harness/nsproxy.py, in the supervisor's own process: https://localhost:<port>, the address the app
                   gets. Trio refuses any other scheme. It records every request and can make them fail.

The proxy's certificate is signed by a CA made for this checkout, whose private key is deleted as soon as it has signed
that one certificate. The CA is trusted in the harness's simulator only (`simctl keychain <udid> add-root-cert`), never
in the Mac's keychain. The certificate's key and the API secret, a new one per start, stay in runs/.tmp/nightscout,
which no run directory or artifact includes, and are never logged.

One Nightscout runs per checkout, in the background under a supervisor (`supervise`), so it outlives the command that
started it. Its record is runs/.tmp/nightscout.json. A start begins with an empty database.

What it holds is read with `th nightscout ...`, through the sim daemon when one runs: the agent's sandbox has no network.
Those reads go to Nightscout directly, so the request log has only what the app and the web page asked for.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import re
import secrets
import shutil
import signal
import string
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import nsproxy
from .config import CONFIG, REPO_ROOT
from .util import HarnessError, log, port_open, read_json, run, which, write_json

STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "nightscout.json"
LOG_FILE = REPO_ROOT / "runs" / ".tmp" / "nightscout.log"
WORK_DIR = REPO_ROOT / "runs" / ".tmp" / "nightscout"      # private (0700): tls/, api-secret, db/, serve.json, requests.jsonl
HOST = "127.0.0.1"
REMOTE = {"ns_get", "ns_control"}
MARK = "[th nightscout]"                                   # the supervisor's own lines in the log

REPO = "https://github.com/nightscout/cgm-remote-monitor.git"
VERSION = "15.0.9"
COMMITS = {"15.0.9": "c6a0d8ed65637bc90d3090e6e7a0f752041c57fd"}     # what the release's tag must be
MIN_NODE = 20
# MongoDB Community for macOS: the last 7.0, which Nightscout's driver (mongodb 5.9) supports. The 5.0 release in
# Nightscout's own compose file has no macOS build. Checksums as MongoDB publishes them beside each archive.
MONGODB = "7.0.28"
MONGODB_SHA256 = {"arm64": "1388a09743db960785de75aa4b5e077fca1767e9c948ccfaafef6280c862e239",
                  "x86_64": "7b50602bba573cfb4dead78b604aa4c1ba809b3cc95879870efbe345ee465742"}
BUILD_SPACE_MB = 1000       # free space a first build needs: the archive, mongod (165 MB) and Nightscout (180 MB)
CERT_DAYS = 397             # iOS refuses a server certificate valid for longer than 398 days
COLLECTIONS = {"entries": "/api/v1/entries.json", "treatments": "/api/v1/treatments.json",
               "devicestatus": "/api/v1/devicestatus.json", "profile": "/api/v1/profile.json"}
SAVED_COUNT = 1000          # of each collection, into the run
_STARTED: dict[int, subprocess.Popen] = {}


# ---------------- what is built once -----------------

def cache_dir() -> Path:
    """Where the built Nightscout and mongod are kept: TH_NIGHTSCOUT_CACHE (on the CI workers a directory that outlives
    a job), when it can be written, else build/nightscout."""
    want = CONFIG.get("TH_NIGHTSCOUT_CACHE")
    if want:
        d = Path(want).expanduser()
        try:
            d.mkdir(parents=True, exist_ok=True)
            if os.access(d, os.W_OK):
                return d
            log(f"TH_NIGHTSCOUT_CACHE={d} is not writable; using build/nightscout")
        except OSError as e:
            log(f"TH_NIGHTSCOUT_CACHE={d} cannot be used ({e}); using build/nightscout")
    d = CONFIG.build_dir / "nightscout"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _arch() -> str:
    arch = platform.machine()
    if platform.system() != "Darwin" or arch not in MONGODB_SHA256:
        raise HarnessError(f"--nightscout: no pinned MongoDB for {platform.system()} {arch}; set TH_NIGHTSCOUT_MONGOD "
                           "to a mongod binary (MongoDB 4.4 to 7.0)")
    return arch


def _need_space(d: Path) -> None:
    free = shutil.disk_usage(d).free // 2**20
    if free < BUILD_SPACE_MB:
        raise HarnessError(f"building Nightscout needs about {BUILD_SPACE_MB} MB free at {d}; {free} MB are")


def _clean_env(**more: str) -> dict[str, str]:
    """The environment for npm's packages, Nightscout and mongod: nothing of the harness's or the job's own, which has
    tokens in it, and no settings of the user's that Nightscout would read."""
    keep = ("PATH", "HOME", "TMPDIR", "LANG", "USER", "LOGNAME", "TZ", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "no_proxy", "NODE_EXTRA_CA_CERTS")
    return {**{k: os.environ[k] for k in keep if k in os.environ}, **more}


def _download(url: str, sha256: str, to: Path) -> None:
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=60) as r, open(to, "wb") as fh:
            while chunk := r.read(1 << 20):
                digest.update(chunk)
                fh.write(chunk)
    except OSError as e:
        raise HarnessError(f"could not download {url}: {e}") from None
    if digest.hexdigest() != sha256:
        raise HarnessError(f"{url} has the SHA-256 {digest.hexdigest()}, not the pinned {sha256}; not used")


def _extract_mongod(archive: Path, to: Path) -> None:
    """The archive's bin/mongod and nothing else, checked to be whole."""
    with tarfile.open(archive) as tar:
        member = next((m for m in tar if m.isfile() and m.name.endswith("/bin/mongod")), None)
        if member is None:
            raise HarnessError(f"{archive.name} has no bin/mongod")
        with tar.extractfile(member) as src, open(to, "wb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
        if to.stat().st_size != member.size:
            raise HarnessError(f"mongod was not extracted whole ({to.stat().st_size} of {member.size} bytes)")
    to.chmod(0o755)


def mongod() -> Path:
    """The mongod binary: TH_NIGHTSCOUT_MONGOD, else the pinned release's, downloaded once and checked."""
    if CONFIG.get("TH_NIGHTSCOUT_MONGOD"):
        p = Path(CONFIG.get("TH_NIGHTSCOUT_MONGOD")).expanduser().resolve()
        if not os.access(p, os.X_OK):
            raise HarnessError(f"TH_NIGHTSCOUT_MONGOD={p} is not a program")
        return p
    arch = _arch()
    cache = cache_dir()
    binary = cache / f"mongod-{MONGODB}-{arch}"
    if binary.exists():
        return binary
    _need_space(cache)
    url = f"https://fastdl.mongodb.org/osx/mongodb-macos-{arch}-{MONGODB}.tgz"
    log(f"downloading MongoDB {MONGODB} ({arch}) from {url} (one-off)")
    work = cache / f".mongod-{os.getpid()}"
    work.mkdir(exist_ok=True)
    try:
        _download(url, MONGODB_SHA256[arch], work / "mongodb.tgz")
        _extract_mongod(work / "mongodb.tgz", work / "mongod")
        cp = subprocess.run([str(work / "mongod"), "--version"], capture_output=True, text=True, env=_clean_env())
        if cp.returncode or f"v{MONGODB}" not in cp.stdout:
            raise HarnessError(f"the downloaded mongod does not run here ({cp.returncode}): {cp.stderr.strip()[-300:]}")
        (work / "mongod").replace(binary)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return binary


def node() -> tuple[Path, int]:
    """Node.js on the PATH and its major version."""
    path = which("node")
    if not path or not which("npm"):
        raise HarnessError(f"--nightscout needs Node.js {MIN_NODE} or newer with npm on the PATH")
    text = run([path, "--version"], quiet=True).stdout.strip()
    m = re.match(r"v(\d+)\.", text)
    if not m or int(m.group(1)) < MIN_NODE:
        raise HarnessError(f"--nightscout needs Node.js {MIN_NODE} or newer; {path} is {text}")
    return Path(path), int(m.group(1))


def _ready(src: Path) -> bool:
    return (src / "lib/server/server.js").exists() and (src / "node_modules").is_dir()


def server() -> tuple[Path, dict]:
    """A built Nightscout: TH_NIGHTSCOUT_DIR (a checkout with `npm install` done), else TH_NIGHTSCOUT_VERSION from the
    cache, cloned and built there the first time."""
    if CONFIG.get("TH_NIGHTSCOUT_DIR"):
        src = Path(CONFIG.get("TH_NIGHTSCOUT_DIR")).expanduser().resolve()
        if not _ready(src):
            raise HarnessError(f"TH_NIGHTSCOUT_DIR={src} is not a built Nightscout checkout (run `npm install` in it)")
        return src, {"version": read_json(src / "package.json", {}).get("version", "?"), "source": str(src)}
    version = (CONFIG.get("TH_NIGHTSCOUT_VERSION") or VERSION).lstrip("v")
    if not re.fullmatch(r"\d+(\.\d+)*[\w.-]*", version):
        raise HarnessError(f"TH_NIGHTSCOUT_VERSION={version}: a release of nightscout/cgm-remote-monitor, such as {VERSION}")
    info = {"version": version, "source": REPO}
    _, major = node()
    cache = cache_dir()
    src = cache / f"nightscout-{version}-node{major}-{platform.machine()}"
    if _ready(src):
        return src, info
    _need_space(cache)
    work = cache / f".build-{os.getpid()}"
    shutil.rmtree(work, ignore_errors=True)
    try:
        log(f"building Nightscout {version} (one-off, about a minute; cached in {cache})")
        env = _clean_env(GIT_TERMINAL_PROMPT="0")
        run(["git", "clone", "--quiet", "--depth", "1", "--branch", version if version[0] == "v" else f"v{version}",
             REPO, str(work)], timeout=300, env=env)
        sha = run(["git", "rev-parse", "HEAD"], cwd=work, quiet=True).stdout.strip()
        if COMMITS.get(version, sha) != sha:
            raise HarnessError(f"Nightscout {version} is commit {sha}, not the pinned {COMMITS[version]}; not used")
        # `npm ci` takes exactly the lock file's packages, each checked against its hash there
        cp = subprocess.run(["npm", "ci", "--omit=dev", "--no-audit", "--no-fund"], cwd=work, capture_output=True, text=True,
                            timeout=1200, env=_clean_env(npm_config_update_notifier="false"))
        if cp.returncode or not _ready(work):
            raise HarnessError(f"npm could not build Nightscout {version} ({cp.returncode}):\n"
                               + (cp.stderr or cp.stdout).strip()[-2000:])
        shutil.rmtree(work / ".git", ignore_errors=True)
        if not _ready(src):         # another start may have built it meanwhile
            shutil.rmtree(src, ignore_errors=True)
            work.replace(src)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return src, info


def prepare() -> dict:
    """Everything a start needs, built or found now: a run calls it before the app's build, so that a machine without
    Node, or a download that fails, is known at once."""
    from concurrent.futures import ThreadPoolExecutor
    node()
    with ThreadPoolExecutor(2) as pool:
        m, s = pool.submit(mongod), pool.submit(server)
        src, info = s.result()
        return {"mongod": str(m.result()), "server": str(src), **info}


# ---------------- certificate and secret -----------------

OPENSSL_CONFIG = """[req]
distinguished_name = dn
prompt = no
[dn]
CN = {name}
[ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
[server]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost, IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""


def _private_dir(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    return d


def _openssl() -> str:
    # macOS's own (LibreSSL): the same on every machine
    return "/usr/bin/openssl" if Path("/usr/bin/openssl").exists() else "openssl"


def _ssl(args: list[str], cwd: Path) -> None:
    cp = subprocess.run([_openssl(), *args], cwd=cwd, capture_output=True, text=True)
    if cp.returncode:
        raise HarnessError(f"openssl {args[0]} failed: {cp.stderr.strip()[-400:]}")


def certificate() -> dict[str, Path]:
    """This checkout's CA certificate and localhost's certificate and key, made once and again a month before they
    expire. The CA's own key signs one certificate and is deleted, so nothing else can ever be signed with it."""
    d = _private_dir(_private_dir(WORK_DIR) / "tls")
    out = {"ca": d / "ca.pem", "cert": d / "server.pem", "key": d / "server.key"}
    if all(p.exists() for p in out.values()) and subprocess.run(
            [_openssl(), "x509", "-checkend", str(30 * 86400), "-noout", "-in", str(out["cert"])],
            capture_output=True).returncode == 0:
        return out
    log("making a certificate for localhost, and the CA the simulator will trust for it")
    old = os.umask(0o077)
    try:
        # the name goes in the file: LibreSSL ignores -subj beside one, and a certificate that has its issuer's name
        # looks self-signed
        (d / "openssl.cnf").write_text(OPENSSL_CONFIG.format(name="trio-test-harness (this checkout only)"))
        _ssl(["req", "-x509", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", str(CERT_DAYS), "-config",
              "openssl.cnf", "-extensions", "ca", "-keyout", "ca.key", "-out", "ca.pem"], d)
        (d / "openssl.cnf").write_text(OPENSSL_CONFIG.format(name="localhost"))
        _ssl(["req", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256", "-config", "openssl.cnf", "-keyout",
              "server.key", "-out", "server.csr"], d)
        _ssl(["x509", "-req", "-sha256", "-days", str(CERT_DAYS), "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
              "-set_serial", f"0x{secrets.token_hex(12)}", "-extfile", "openssl.cnf", "-extensions", "server",
              "-out", "server.pem"], d)
    finally:
        os.umask(old)
        for name in ("ca.key", "server.csr", "openssl.cnf"):
            (d / name).unlink(missing_ok=True)
    return out


def _new_secret() -> str:
    # letters and digits only: it is typed on the simulator's keyboard. 24 of them are 142 bits.
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(24))


def api_secret() -> str:
    """The running Nightscout's API secret. For typing into the app: never log it, never write it into a run."""
    try:
        return (WORK_DIR / "api-secret").read_text().strip()
    except OSError:
        raise _not_running() from None


def _hide(text: str) -> str:
    """`text` without the API secret, in the clear or as the SHA-1 the app sends."""
    try:
        s = (WORK_DIR / "api-secret").read_text().strip()
    except OSError:
        return text
    for v in (s, hashlib.sha1(s.encode()).hexdigest()) if s else ():
        text = text.replace(v, nsproxy.HIDDEN)
    return text


# ---------------- the supervisor -----------------

def server_env(cfg: dict) -> dict[str, str]:
    """Nightscout's settings: open to read, so the web page needs no login; no alarms over the chart; nothing that
    calls an outside service (those are plugins with keys of their own, and none is given)."""
    return _clean_env(
        HOME=str(cfg["home"]), NODE_ENV="production", PORT=str(cfg["server_port"]), HOSTNAME=HOST, NIGHTSCOUT_HOSTNAME=HOST,
        MONGO_CONNECTION=f"mongodb://{HOST}:{cfg['mongod_port']}/nightscout", API_SECRET_FILE=str(cfg["secret_file"]),
        INSECURE_USE_HTTP="true", SECURE_HSTS_HEADER="false", AUTH_DEFAULT_ROLES="readable", DISPLAY_UNITS="mg/dl",
        CUSTOM_TITLE="Trio test harness", THEME="colors", TIME_FORMAT="12", LANGUAGE="en",
        ENABLE="careportal iob cob basal openaps pump", SHOW_PLUGINS="iob cob basal openaps pump", SHOW_FORECAST="openaps",
        DEVICESTATUS_ADVANCED="true", ALARM_TYPES="simple",
        **{f"ALARM_{k}": "off" for k in ("URGENT_HIGH", "HIGH", "LOW", "URGENT_LOW", "TIMEAGO_WARN", "TIMEAGO_URGENT")})


def _say(text: str) -> None:
    print(f"{MARK} {time.strftime('%H:%M:%S')} {text}", flush=True)


def _control_server(port: int, proxy: nsproxy.Proxy) -> ThreadingHTTPServer:
    """The proxy's switchboard on a loopback port of its own: GET / (the fault in force), POST / (set or clear one)."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a) -> None:
            pass

        def _reply(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            self._reply(200, {"fault": proxy.faults.current(), "listening": proxy.listening})

        def do_POST(self) -> None:
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                was = proxy.clear_fault() if body.get("clear") else None
                if not body.get("clear"):
                    proxy.set_fault(nsproxy.make_fault(**body))
            except (ValueError, TypeError) as e:
                self._reply(400, {"error": str(e)})
                return
            self._reply(200, {"fault": proxy.faults.current(), "was": was, "listening": proxy.listening})

    srv = ThreadingHTTPServer((HOST, port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _wait_port(port: int, proc: subprocess.Popen, what: str, timeout: float) -> None:
    deadline = time.time() + timeout
    while not port_open(HOST, port, 0.5):
        if proc.poll() is not None:
            raise HarnessError(f"{what} exited ({proc.returncode}) while starting")
        if time.time() > deadline:
            raise HarnessError(f"{what} did not open its port in {timeout:.0f} s")
        time.sleep(0.1)


def supervise(cfg: dict) -> int:
    """Runs mongod, Nightscout and the proxy until told to stop, or until one of them dies, which ends the others: a
    database that went away must not look like an upload that failed."""
    children: list[tuple[str, subprocess.Popen]] = []

    def leave(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGINT, leave)
    proxy = None
    try:
        with open(cfg["mongod_log"], "w") as fh:
            db = subprocess.Popen([cfg["mongod"], "--dbpath", cfg["db"], "--port", str(cfg["mongod_port"]), "--bind_ip", HOST,
                                   "--nounixsocket", "--quiet", "--wiredTigerCacheSizeGB", "0.25", "--setParameter",
                                   "diagnosticDataCollectionEnabled=false"], stdout=fh, stderr=subprocess.STDOUT,
                                  env=_clean_env())
        children.append(("mongod", db))
        _wait_port(cfg["mongod_port"], db, "mongod", 40)
        _say(f"mongod up on {HOST}:{cfg['mongod_port']}")
        ns = subprocess.Popen([cfg["node"], "lib/server/server.js"], cwd=cfg["server"], env=server_env(cfg))
        children.append(("Nightscout", ns))
        _wait_port(cfg["server_port"], ns, "Nightscout", 60)
        _say(f"Nightscout up on {HOST}:{cfg['server_port']}")
        proxy = nsproxy.Proxy(cfg["port"], (HOST, cfg["server_port"]), Path(cfg["cert"]), Path(cfg["key"]),
                              nsproxy.RequestLog(Path(cfg["requests"])))
        proxy.start()
        _control_server(cfg["control_port"], proxy)
        _say(f"proxy up on https://localhost:{cfg['port']}")
        touched = 0.0
        while True:
            for name, proc in children:
                if proc.poll() is not None:
                    _say(f"{name} exited ({proc.returncode}); stopping")
                    return 1
            if time.time() - touched > 600:
                # the workers' cache cleaner leaves alone what was written in the last hour
                touched = time.time()
                for p in cfg.get("in_use", []):
                    try:
                        os.utime(p)
                    except OSError:
                        pass
            time.sleep(0.5)
    except HarnessError as e:
        _say(str(e))
        return 1
    finally:
        if proxy:
            proxy.stop()
        for name, proc in reversed(children):
            if proc.poll() is None:
                proc.terminate()
        for name, proc in reversed(children):
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()


# ---------------- running it -----------------

def record() -> dict | None:
    s = read_json(STATE_FILE)
    return s if isinstance(s, dict) else None


def current() -> dict | None:
    """The running Nightscout's record, or None."""
    from .faketandem import _alive
    s = record()
    return s if s and _alive(s.get("pid")) else None


def start(prepared: dict | None = None, *, startup_timeout: float = 110.0, save_to: Path | None = None) -> dict:
    """A new Nightscout with an empty database and a new API secret (a running one is stopped, its side of the run kept
    in `save_to`). `prepared`: what `prepare` returned."""
    from .faketandem import _free_port
    prepared = prepared or prepare()
    node_path, _ = node()
    cert = certificate()
    stop(save_to=save_to)      # only now: a start that cannot go ahead leaves the running one alone
    _private_dir(WORK_DIR)
    for name in ("db", "home"):
        shutil.rmtree(WORK_DIR / name, ignore_errors=True)
        _private_dir(WORK_DIR / name)
    secret_file = WORK_DIR / "api-secret"
    secret_file.unlink(missing_ok=True)
    with open(os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        fh.write(_new_secret())
    ports: list[int] = []
    while len(ports) < 4:
        if (p := _free_port()) not in ports:
            ports.append(p)
    cfg = {"mongod": prepared["mongod"], "node": str(node_path), "server": prepared["server"], "port": ports[0],
           "server_port": ports[1], "mongod_port": ports[2], "control_port": ports[3], "cert": str(cert["cert"]),
           "key": str(cert["key"]), "secret_file": str(secret_file), "db": str(WORK_DIR / "db"),
           "home": str(WORK_DIR / "home"), "mongod_log": str(WORK_DIR / "mongod.log"),
           "requests": str(WORK_DIR / "requests.jsonl"),
           "in_use": [p for p in (prepared["mongod"], prepared["server"]) if Path(p).is_relative_to(cache_dir())]}
    write_json(WORK_DIR / "serve.json", cfg)
    url = f"https://localhost:{cfg['port']}"
    log(f"starting Nightscout {prepared.get('version')} at {url} (log {LOG_FILE})")
    with open(LOG_FILE, "w") as fh:
        # its own session, so it outlives this command and a stop takes all of it together
        proc = subprocess.Popen([sys.executable, "-m", "harness.nightscout", str(WORK_DIR / "serve.json")],
                                stdout=fh, stderr=subprocess.STDOUT, cwd=str(REPO_ROOT), start_new_session=True)
    _STARTED[proc.pid] = proc
    state = {"pid": proc.pid, "url": url, "server": f"http://{HOST}:{cfg['server_port']}",
             "control": f"http://{HOST}:{cfg['control_port']}", "ca": str(cert["ca"]), "requests": cfg["requests"],
             "log": str(LOG_FILE), "version": prepared.get("version"), "source": prepared.get("source"),
             "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    deadline = time.time() + startup_timeout
    while True:
        if proc.poll() is not None:
            raise HarnessError(f"Nightscout did not stay up ({proc.returncode}):\n{_tail()}")
        try:
            _http(state["control"], "GET", "/", timeout=2)       # the supervisor opens this port last
            _http(state["server"], "GET", "/api/v1/status.json", timeout=5)
            break
        except HarnessError:
            if time.time() > deadline:
                _kill(proc.pid)
                raise HarnessError(f"Nightscout did not come up in {startup_timeout:.0f} s:\n{_tail()}") from None
            time.sleep(0.3)
    write_json(STATE_FILE, state)
    return state


def _kill(pid: int) -> None:
    from .faketandem import _alive
    try:
        os.kill(pid, signal.SIGTERM)        # the supervisor ends its children, mongod last
        for _ in range(48):
            if not _alive(pid):
                break
            time.sleep(0.25)
        else:
            os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc = _STARTED.pop(pid, None)
    if proc:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _tail(n: int = 30) -> str:
    return "\n".join(log_lines()[-n:])


def log_lines() -> list[str]:
    """Nightscout's and the supervisor's output, the secret and the values nsproxy hides taken out."""
    try:
        text = _hide(LOG_FILE.read_text(errors="replace"))
    except OSError:
        return []
    # Nightscout prints what it stores as JavaScript objects: `deviceToken: 'abc'`
    names = "deviceToken|teamID|api_?secret|token|apnsKey|keyId|sharedSecret"
    text = re.sub(rf"(?i)(\b(?:{names})['\"]?:\s*)(['\"])[^'\"\n]+\2", rf"\1\2{nsproxy.HIDDEN}\2", text)
    return text.splitlines()


def stop(save_to: Path | None = None) -> bool:
    """Stop Nightscout and delete its database and secret; with `save_to` (a run directory), first keep what it holds
    and what it was asked. Returns whether one was running."""
    state = current()
    if save_to and (state or record()):
        save(save_to)
    if state:
        _kill(state["pid"])
        log(f"stopped Nightscout (pid {state['pid']})")
    STATE_FILE.unlink(missing_ok=True)
    for name in ("db", "home"):
        shutil.rmtree(WORK_DIR / name, ignore_errors=True)
    (WORK_DIR / "api-secret").unlink(missing_ok=True)
    return bool(state)


def save_dir(run_dir: Path) -> Path:
    """nightscout/ in the run; in a run of several pump scenarios, a directory per scenario in it."""
    from . import rounds
    base = Path(run_dir) / "nightscout"
    r = rounds.state(run_dir)
    return base / rounds.round_dir_name(r["current"], r["plan"][r["current"]]["scenario"]) if r else base


def save(run_dir: Path) -> list[Path]:
    """Nightscout's side of a run, into its directory: nightscout/{entries,treatments,devicestatus,profile}.json as it
    holds them, requests.jsonl (every request the proxy saw) and nightscout.log."""
    out = save_dir(run_dir)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name in COLLECTIONS if current() else ():
        try:
            (out / f"{name}.json").write_text(json.dumps(collection(name, SAVED_COUNT), indent=1))
            written.append(out / f"{name}.json")
        except HarnessError as e:
            log(f"Nightscout's {name} not saved: {e}")
    if rows := requests():
        (out / "requests.jsonl").write_text(_hide("".join(json.dumps(r) + "\n" for r in rows)))
        written.append(out / "requests.jsonl")
    if lines := log_lines():
        (out / "nightscout.log").write_text("\n".join(lines) + "\n")
        written.append(out / "nightscout.log")
    return written


# ---------------- talking to it -----------------

def _http(base: str, method: str, path: str, body=None, timeout: float = 20, headers: dict | None = None):
    conn = http.client.HTTPConnection(base.split("//", 1)[-1], timeout=timeout)
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None,
                     {"Content-Type": "application/json", "Accept": "application/json", **(headers or {})})
        r = conn.getresponse()
        data = r.read()
    except (OSError, http.client.HTTPException) as e:
        raise HarnessError(f"Nightscout ({base}{path.split('?')[0]}) did not answer: {type(e).__name__}: {e}") from None
    finally:
        conn.close()
    try:
        out = json.loads(data) if data else None
    except ValueError:
        out = data.decode(errors="replace")
    if r.status >= 400:
        why = out.get("error") or out.get("message") if isinstance(out, dict) else out
        raise HarnessError(f"Nightscout {method} {path.split('?')[0]}: {r.status} {why or ''}".strip())
    return out


def _not_running() -> HarnessError:
    return HarnessError("no Nightscout is running for this checkout: start one with `th nightscout start`, or run "
                        "trio-test-e2e with --nightscout")


def ns_get(target: str, path: str):
    """GET from Nightscout itself, not through the proxy; its secrets hidden."""
    state = current()
    if not state:
        raise _not_running()
    if not path.startswith("/api/"):
        raise HarnessError(f"nightscout: {path!r} is not under /api/")
    return nsproxy.redact(_http(state["server"], "GET", path))


def ns_control(target: str, body: dict | None = None) -> dict:
    """The proxy's fault: read it, set one (nsproxy.make_fault's options), or {"clear": true}."""
    state = current()
    if not state:
        raise _not_running()
    return _http(state["control"], "POST" if body else "GET", "/", body)


def _remote(method: str, *args):
    """Through the sim daemon when one runs (the agent's sandbox reaches only its socket), else directly."""
    from . import daemon as Dm
    if Dm.is_running("sim"):
        try:
            return Dm.RemoteDriver("sim", timeout=60)._call(method, *args)
        except HarnessError as e:
            if method in str(e) and "AttributeError" in str(e):
                raise HarnessError("the running sim daemon predates `th nightscout`; restart it: `th daemon stop "
                                   "--target sim`, then `th daemon start --target sim`") from None
            raise
    return globals()[method]("sim", *args)


def collection(name: str, count: int = 100) -> list[dict]:
    """What Nightscout holds in `name` (COLLECTIONS), newest first."""
    out = _remote("ns_get", f"{COLLECTIONS[name]}?count={count}")
    return out if isinstance(out, list) else [out] if out else []


def control(body: dict | None = None) -> dict:
    return _remote("ns_control", body)


def requests() -> list[dict]:
    """The proxy's log of this start: requests and events, oldest first (harness/nsproxy.py)."""
    return nsproxy.read_log(WORK_DIR / "requests.jsonl")


def wait_for_request(method: str, path: str, *, since: float, timeout: float) -> dict | None:
    """The first request to `path` answered with a success after `since`, or None."""
    deadline = time.time() + timeout
    while True:
        rows = nsproxy.filter_rows(requests(), method=method, path=path, status="ok", since=since)
        if rows or time.time() > deadline:
            return rows[0] if rows else None
        time.sleep(1)


def status() -> dict:
    state = current()
    if not state:
        raise _not_running()
    rows = requests()
    app = [r for r in rows if r.get("secret")]
    return {"url": state["url"], "version": state["version"], "started": state["started"],
            "holds": {n: len(collection(n, SAVED_COUNT)) for n in COLLECTIONS},
            "fault": control()["fault"],
            "requests": {"app": len(app), "failed": sum(r["status"] >= 400 for r in app),
                         "last": app[-1]["time"] if app else None}}


def summary(s: dict | None = None) -> list[str]:
    s = s or status()
    h, r = s["holds"], s["requests"]
    return [f"Nightscout {s['version']} at {s['url']}, started {s['started']}",
            f"holds {h['entries']} glucose entries, {h['treatments']} treatments, {h['devicestatus']} device statuses, "
            f"{h['profile']} profile(s)",
            f"requests from the app: {r['app']} ({r['failed']} failed)" + (f", the last at {r['last']}" if r["last"] else ""),
            f"fault: {nsproxy.describe_fault(s['fault'])}"]


def trust(drv) -> None:
    """Has the harness's simulator trust this checkout's CA. That simulator's own trust store, not the Mac's."""
    state = current()
    if not state:
        raise _not_running()
    drv.trust_root_cert(state["ca"])


def agent_notes(run_dir: Path) -> str:
    """ci/agent-nightscout.md for a run with a Nightscout, with how far its setup got; empty for any other."""
    try:
        meta = json.loads((Path(run_dir) / "run.json").read_text()).get("nightscout") or {}
    except (OSError, ValueError):
        return ""
    if not meta:
        return ""
    state = ("The setup has connected Trio to it and turned uploading on (Allow Uploading to Nightscout, Upload Glucose)."
             if meta.get("connected") else
             "Trio is **not connected** to it yet: `./trio-test-harness nightscout connect` does that through Trio's own "
             "screens and turns uploading on.")
    return ((REPO_ROOT / "ci" / "agent-nightscout.md").read_text()
            .replace("{version}", str(meta.get("version") or "")).replace("{state}", state))


if __name__ == "__main__":
    sys.exit(supervise(read_json(Path(sys.argv[1]))))
