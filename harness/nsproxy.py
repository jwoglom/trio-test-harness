"""The HTTPS proxy in front of the harness's Nightscout (harness/nightscout.py): TLS for an app that takes only
`https://`, a record of every request, and failures on demand.

Nightscout itself runs on plain HTTP on the loopback. The proxy ends the app's TLS there, passes each request on and
writes it down (`RequestLog`): method, path, status, time, body, and whether it carried an API secret, never the secret.
Nightscout stores an entry under its time and type, so a reading uploaded twice is one entry in its database and two
requests here.

`Faults` holds the one failure in force: an HTTP status in place of Nightscout's answer, a delay before passing the
request on, or a refused connection, each until cleared, for a time, or for a number of requests. A connection is
refused by closing the listening socket, as a server that is down does; for a number of requests, which needs something
to count, each connection is accepted and reset instead.

A WebSocket upgrade (Nightscout's web page) is passed through as bytes. Standard library only.
"""
from __future__ import annotations

import http.client
import json
import re
import select
import socket
import ssl
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

HOST = "127.0.0.1"
FAULT_KINDS = ("status", "refuse", "delay")
DEFAULT_FAULT_PATH = "/api/"        # what a status or a delay applies to: the app's calls, not the web page's own files
MAX_BODY_LOGGED = 256 * 1024
UPSTREAM_TIMEOUT = 130.0
IDLE_TIMEOUT = 120.0
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
              "transfer-encoding", "upgrade", "proxy-connection"}
HIDDEN = "(hidden)"
# Values that are secrets or name a device or a developer: Trio's profile carries its push token and team ID.
SECRET_KEYS = {"apisecret", "secret", "token", "accesstoken", "jwt", "password", "devicetoken", "teamid", "apnskey",
               "keyid", "sharedsecret"}
SECRET_QUERY = re.compile(r"(?i)([?&](?:api[-_]?secret|secret|token|jwt)=)[^&#\s]*")


def _key(name) -> str:
    return re.sub(r"[^a-z]", "", str(name).lower())


def redact(value):
    """`value` (parsed JSON) with the values of SECRET_KEYS hidden, at any depth."""
    if isinstance(value, dict):
        return {k: (HIDDEN if _key(k) in SECRET_KEYS and v not in (None, "", [], {}) else redact(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def redact_path(path: str) -> str:
    return SECRET_QUERY.sub(rf"\1{HIDDEN}", path)


def loggable_body(raw: bytes):
    """A request's body for the log: JSON parsed and redacted, anything else only described."""
    if not raw:
        return None
    if len(raw) > MAX_BODY_LOGGED:
        return f"({len(raw)} bytes, not kept)"
    try:
        return redact(json.loads(raw))
    except ValueError:
        return f"({len(raw)} bytes, not JSON)"


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"


class RequestLog:
    """Requests and events (a fault set or over, a failed TLS handshake), one JSON object per line in `path`."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._n = 0
        path.write_text("")

    def add(self, **row) -> dict:
        with self._lock:
            self._n += 1
            t = row.pop("t", None) or time.time()
            row = {"n": self._n, "time": _iso(t), "t": round(t, 3), **row}
            with open(self.path, "a") as fh:
                fh.write(json.dumps(row) + "\n")
        return row

    def event(self, what: str, text: str) -> dict:
        return self.add(event=what, note=text)


def describe_fault(f: dict | None) -> str:
    if not f:
        return "none"
    what = {"status": f"HTTP {f.get('status')}", "refuse": "connections refused",
            "delay": f"answers delayed by {f.get('delay'):g} s" if f.get("delay") is not None else "delay"}[f["kind"]]
    scope = "" if f["kind"] == "refuse" else \
        " for " + (f"{f['method']} " if f.get("method") else "") + (f"{f['path']}" if f.get("path") else "every request")
    until = []
    if f.get("left") is not None:
        until.append(f"{f['left']} more request(s)")
    if f.get("until"):
        until.append(f"{max(0, f['until'] - time.time()):.0f} s more")
    # a closed port sees no requests to count
    hits = "" if f["kind"] == "refuse" and f.get("left") is None else f" ({f.get('hits', 0)} so far)"
    return what + scope + (", " + " or ".join(until) if until else ", until cleared") + hits


def make_fault(kind: str, *, status: int | None = None, delay: float | None = None, seconds: float | None = None,
               count: int | None = None, path: str | None = None, method: str | None = None) -> dict:
    """A fault from its options; ValueError for ones that make no sense."""
    if kind not in FAULT_KINDS:
        raise ValueError(f"fault: one of {', '.join(FAULT_KINDS)}")
    if kind == "status" and not (isinstance(status, int) and 400 <= status <= 599):
        raise ValueError("fault status: 400 to 599")
    if kind == "delay" and not (delay is not None and 0 < delay <= 600):
        raise ValueError("fault delay: more than 0 and at most 600 seconds")
    if seconds is not None and not 0 < seconds <= 86400:
        raise ValueError("fault time: more than 0 seconds and at most a day")
    if count is not None and count < 1:
        raise ValueError("fault count: 1 or more")
    if kind == "refuse" and (path is not None or method):
        raise ValueError("a refused connection has no path or method yet: it refuses every request")
    return {"kind": kind, "status": status if kind == "status" else None, "delay": delay if kind == "delay" else None,
            "left": count, "until": time.time() + seconds if seconds else None, "hits": 0,
            "path": None if kind == "refuse" else DEFAULT_FAULT_PATH if path is None else path,
            "method": method.upper() if method else None}


class Faults:
    """The fault in force, one at a time."""

    def __init__(self, log: RequestLog):
        self._lock = threading.Lock()
        self._fault: dict | None = None
        self._log = log
        self.changed = threading.Event()        # set when the fault is cleared or replaced: ends a running delay

    def set(self, fault: dict) -> dict:
        with self._lock:
            self._fault = fault
            self.changed.set()
            self.changed = threading.Event()
        self._log.event("fault", f"set: {describe_fault(fault)}")
        return dict(fault)

    def clear(self, why: str = "cleared") -> dict | None:
        with self._lock:
            old, self._fault = self._fault, None
            self.changed.set()
            self.changed = threading.Event()
        if old:
            self._log.event("fault", why + ("" if old["kind"] == "refuse" else f" after {old['hits']} request(s)"))
        return old

    def current(self) -> dict | None:
        """The fault in force; one whose time is up is over."""
        with self._lock:
            f = self._fault
            over = bool(f and f["until"] and time.time() >= f["until"])
        if over:
            self.clear("over: its time is up")
            return None
        return dict(f) if f else None

    def take(self, method: str, path: str) -> dict | None:
        """The fault for this request, counted against its number of requests; None when the request goes through."""
        if not self.current():
            return None
        with self._lock:
            f = self._fault
            if not f or f["kind"] == "refuse" or (f["method"] and f["method"] != method) or (f["path"] and f["path"] not in path):
                return None
            return self._count(f)

    def take_connection(self) -> bool:
        """Whether to reset this connection: a refusal for a number of requests."""
        f = self.current()
        if not f or f["kind"] != "refuse" or f["left"] is None:
            return False
        with self._lock:
            f = self._fault
            return bool(f and self._count(f))

    def _count(self, f: dict) -> dict:
        f["hits"] += 1
        taken = dict(f)
        if f["left"] is not None:
            f["left"] -= 1
            if f["left"] <= 0:
                self._fault = None
                self._log.event("fault", f"over: it was for {f['hits']} request(s)")
        return taken

    def refusing(self) -> bool:
        """Whether the listening socket is to be closed."""
        f = self.current()
        return bool(f and f["kind"] == "refuse" and f["left"] is None)


class Proxy:
    """Serves https://localhost:`port` from the Nightscout at `upstream`."""

    def __init__(self, port: int, upstream: tuple[str, int], cert: Path, key: Path, log: RequestLog):
        self.port, self.upstream, self.log = port, upstream, log
        self.faults = Faults(log)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_cert_chain(str(cert), str(key))
        self._listener: socket.socket | None = None
        self._connections: set[socket.socket] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def listening(self) -> bool:
        return self._listener is not None

    def start(self) -> None:
        self._open()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self._close()

    def set_fault(self, fault: dict) -> dict:
        """Puts `fault` in force, and returns once it is: a refusal has closed the port and every open connection."""
        state = self.faults.set(fault)
        if fault["kind"] == "refuse":
            deadline = time.time() + 3
            while fault["left"] is None and self.listening and time.time() < deadline:
                time.sleep(0.02)
            self._drop_connections()        # a kept-alive one would carry requests past the refusal
        return state

    def clear_fault(self) -> dict | None:
        old = self.faults.clear()
        deadline = time.time() + 3
        while not self.listening and time.time() < deadline:
            time.sleep(0.02)
        return old

    # ---- connections ----
    def _open(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HOST, self.port))
        s.listen(64)
        s.settimeout(0.1)
        self._listener = s

    def _close(self) -> None:
        s, self._listener = self._listener, None
        if s:
            s.close()
        self._drop_connections()

    def _drop_connections(self) -> None:
        with self._lock:
            conns = list(self._connections)
        for c in conns:
            try:
                # the plain socket's shutdown: SSLSocket's would drop the TLS state under the thread reading it
                socket.socket.shutdown(c, socket.SHUT_RDWR)
            except OSError:
                pass

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                if self.faults.refusing():
                    if self._listener:
                        self._close()
                    time.sleep(0.05)
                    continue
                if not self._listener:
                    self._open()
                conn, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError as e:
                self.log.event("proxy", f"not accepting: {e}")
                time.sleep(0.2)
                continue
            if self.faults.take_connection():
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))    # close() resets it
                conn.close()
                self.log.add(method="", path="", status=0, ms=0, fault="connection reset")
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(15)
        try:
            tls = self.context.wrap_socket(conn, server_side=True)
        except (OSError, ValueError) as e:      # ssl.SSLError is an OSError
            conn.close()
            self._note_tls(e)
            return
        tls.settimeout(IDLE_TIMEOUT)
        with self._lock:
            self._connections.add(tls)
        try:
            _Handler(tls, (HOST, 0), self)
        except (OSError, ValueError) as e:       # the client left, or a fault dropped the connection
            self._note_tls(e)       # with TLS 1.3 a client's refusal of the certificate arrives only here
        finally:
            with self._lock:
                self._connections.discard(tls)
            try:
                tls.close()
            except OSError:
                pass


    def _note_tls(self, e: Exception) -> None:
        if "alert" in str(e).lower():
            self.log.event("tls", f"a client ended the TLS handshake ({getattr(e, 'reason', None) or e}): it does not "
                                  "trust the harness's certificate")


class _Handler(BaseHTTPRequestHandler):
    """One connection; `self.server` is the Proxy."""
    protocol_version = "HTTP/1.1"
    server: Proxy

    def log_message(self, *args) -> None:
        pass

    def _read_body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = b""
            while True:
                size = int(self.rfile.readline().split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    return out
                out += self.rfile.read(size)
                self.rfile.readline()
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def _relay(self) -> None:
        started = time.time()
        body = self._read_body()
        parsed = loggable_body(body)
        row = {"t": started, "method": self.command, "path": redact_path(self.path),
               "secret": bool(self.headers.get("api-secret")), "bytes": len(body)}
        if isinstance(parsed, list):
            row["items"] = len(parsed)
        if parsed is not None:
            row["body"] = parsed

        def done(status: int, **more) -> None:
            self.server.log.add(**row, status=status, ms=int((time.time() - started) * 1000), **more)

        faults = self.server.faults
        changed = faults.changed
        fault = faults.take(self.command, self.path)
        note = {}
        if fault and fault["kind"] == "status":
            done(fault["status"], fault="injected status")
            self._answer(fault["status"], b'{"status":%d,"message":"injected by th nightscout fail"}' % fault["status"])
            return
        if fault:
            changed.wait(fault["delay"])
            note = {"fault": f"delayed {time.time() - started:.1f} s"}
        if "websocket" in (self.headers.get("Upgrade") or "").lower():
            done(101, **note)
            self._tunnel()
            return
        try:
            up = http.client.HTTPConnection(*self.server.upstream, timeout=UPSTREAM_TIMEOUT)
            up.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            for k, v in self.headers.items():
                if k.lower() not in HOP_BY_HOP | {"content-length", "expect"}:
                    up.putheader(k, v)
            up.putheader("X-Forwarded-Proto", "https")
            up.putheader("Connection", "close")
            if body or self.command in ("POST", "PUT", "PATCH"):
                up.putheader("Content-Length", str(len(body)))
            up.endheaders(body or None)
            answer = up.getresponse()
            data = answer.read()
            up.close()
        except (OSError, http.client.HTTPException) as e:
            done(502, error=f"Nightscout did not answer: {type(e).__name__}", **note)
            self._answer(502, b'{"status":502,"message":"Nightscout did not answer the harness\'s proxy"}')
            return
        done(answer.status, **note)
        self.send_response_only(answer.status, answer.reason)
        for k, v in answer.getheaders():
            if k.lower() not in HOP_BY_HOP | {"content-length"}:
                self.send_header(k, v)
        if self.command == "HEAD" and answer.getheader("Content-Length"):
            self.send_header("Content-Length", answer.getheader("Content-Length"))
        elif answer.status not in (204, 304):
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _relay

    def _answer(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _tunnel(self) -> None:
        """The upgrade request to Nightscout as it came, then bytes both ways until either side ends. One thread: an SSL
        connection must not be read and written at the same time from two."""
        self.close_connection = True
        client = self.connection
        with socket.create_connection(self.server.upstream, timeout=10) as up:
            head = f"{self.command} {self.path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in self.headers.items())
            up.sendall(head.encode("latin-1") + b"\r\n")
            while True:
                ready = [client] if client.pending() else select.select([client, up], [], [], IDLE_TIMEOUT)[0]
                if not ready:
                    return
                for src in ready:
                    data = src.recv(65536)
                    if not data:
                        return
                    (up if src is client else client).sendall(data)


# ---------------- reading the log -----------------

def read_log(path: Path) -> list[dict]:
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:      # a line being written
            continue
    return out


def filter_rows(rows: list[dict], *, method: str | None = None, path: str | None = None, status: str | None = None,
                since: float | None = None, everything: bool = False, last: int | None = None) -> list[dict]:
    """Requests to Nightscout's API and the events between them; `everything` adds the web page's own files.
    `status`: 200, 5xx, `ok` (below 400) or `failed` (400 up, or no answer)."""
    def match(r: dict) -> bool:
        if since is not None and r["t"] < since:
            return False
        if "event" in r:
            return not (method or path or status)
        if method and r["method"] != method.upper():
            return False
        if path and path not in r["path"]:
            return False
        code = r["status"]
        if status and not {"ok": 0 < code < 400, "failed": code >= 400 or code == 0}.get(
                status, str(code) == status or (len(status) == 3 and status[1:] == "xx" and str(code)[:1] == status[0])):
            return False
        return everything or bool(path) or r["path"] == "" or urlsplit(r["path"]).path.startswith("/api/")
    out = [r for r in rows if match(r)]
    return out[-last:] if last else out
