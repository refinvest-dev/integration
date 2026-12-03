"""Owned loopback TLS hops for a synthetic fleet; no identity or authority decisions."""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import ssl
import threading
from urllib.parse import urlsplit

AUTHORITY_PATH = "/internal/trading-review/v1/delegations/check"
METADATA_PATH = re.compile(r"/internal/trading-review/v1/(accounts|books)/[1-9][0-9]{0,18}")
IMPORT_CREATE_PATH = re.compile(r"/internal/trading-review/v1/books/([1-9][0-9]{0,18})/imports")
IMPORT_SESSION_GET_PATH = re.compile(r"/internal/trading-review/v1/import-sessions/([1-9][0-9]{0,18})")
IMPORT_FIXTURE_RESPONSE_LIMIT = 2 * 1024 * 1024
IMPORT_LIST_FIXTURE_RESPONSE_LIMIT = 128 * 1024 * 1024
TRACE_PARENT = re.compile(r"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}")
PAGE_QUERY = r"\?page=(0|[1-9][0-9]{0,9})&size=([1-9][0-9]{0,2})"


def import_path(path, pattern):
    match = pattern.fullmatch(path)
    return match is not None and int(match[1]) <= (1 << 63) - 1


def import_create_path(path):
    return import_path(path, IMPORT_CREATE_PATH)


def import_list_path(path):
    match = re.fullmatch(IMPORT_CREATE_PATH.pattern + PAGE_QUERY, path)
    return bool(match and int(match[1]) <= (1 << 63) - 1 and int(match[2]) <= (1 << 31) - 1
                and int(match[3]) <= 100)


def list_page_path(path, account_list=False, book_list=False):
    prefix = "/internal/trading-review/v1/accounts"
    if account_list:
        match = re.fullmatch(prefix + PAGE_QUERY, path)
        if match:
            return int(match[1]) <= 2147483647 and int(match[2]) <= 100
    if book_list:
        match = re.fullmatch(prefix + r"/([1-9][0-9]{0,18})/books" + PAGE_QUERY, path)
        if match:
            return int(match[1]) <= 9223372036854775807 and int(match[2]) <= 2147483647 and int(match[3]) <= 100
    return False


def read_path(path, account_list=False, book_list=False):
    return bool(METADATA_PATH.fullmatch(path)) or list_page_path(path, account_list, book_list)


def relay_failure(error):
    """Never retain exception messages, URLs, headers, or response bodies."""
    summary, seen = [], set()
    while error is not None and id(error) not in seen and len(seen) < 16:
        seen.add(id(error))
        item = {"type": type(error).__name__}
        for name in ("errno", "winerror"):
            value = getattr(error, name, None)
            if type(value) is int:
                item[name] = value
        summary.append(item)
        error = error.__cause__ or error.__context__
    return summary


def loopback_origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or parsed.hostname != "127.0.0.1" or not parsed.port or parsed.path or
            parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("A fixed loopback TLS origin is required")
    return value


class ServingTargets:
    """Fixture routing membership; a live health endpoint alone never confirms a node."""
    def __init__(self):
        self._targets = {}
        self._serving = set()
        self._selected = None
        self._diagnostic = False
        self._lock = threading.Lock()

    def register(self, label, origin):
        origin = loopback_origin(origin)
        if not re.fullmatch(r"(core|go)-[ab]", label):
            raise ValueError("Unknown fixture node")
        with self._lock:
            if label in self._targets:
                raise ValueError("Node already registered")
            self._targets[label] = origin

    def confirm(self, label):
        with self._lock:
            if label not in self._targets:
                raise ValueError("Unknown fixture node")
            self._serving.add(label)

    def exclude(self, label):
        with self._lock:
            self._serving.discard(label)
            if self._selected == label:
                self._selected = next(iter(sorted(self._serving)), None)
                self._diagnostic = False

    def select(self, label, *, diagnostic=False):
        with self._lock:
            if label not in self._targets or (label not in self._serving and not diagnostic):
                raise ValueError("Unconfirmed fixture node")
            self._selected, self._diagnostic = label, diagnostic

    def target(self):
        with self._lock:
            if self._selected is None:
                raise ValueError("No serving fixture node")
            return self._selected, self._targets[self._selected], self._diagnostic


class TokenSlot:
    """At most one delegation in private memory, never part of evidence or repr."""
    def __init__(self):
        self._value = None
        self._lock = threading.Lock()

    def put(self, value):
        with self._lock:
            self._value = value if value and len(value) <= 4096 else None

    def peek(self):
        with self._lock:
            return self._value

    def clear(self):
        self.put(None)

    def __repr__(self):
        return "TokenSlot(redacted)"


class ImportReplyProbe:
    """Observe synthetic Import calls and optionally lose one complete upstream 201."""
    def __init__(self):
        self._lock = threading.Lock()
        self._requests = []
        self._started = 0
        self._drop_pending = False

    def arm_drop(self):
        with self._lock:
            if self._drop_pending:
                raise ValueError("Import response loss already pending")
            self._drop_pending = True

    def begin_request(self):
        with self._lock:
            self._started += 1
            return self._started <= 64

    def started_requests(self):
        with self._lock:
            return self._started

    def observe_request(self, key, body, headers, *, method="POST"):
        parent = headers.get("traceparent", "")
        record = {
            "method": method,
            "keySha256": hashlib.sha256(key.encode("ascii")).hexdigest() if key else None,
            "requestSha256": hashlib.sha256(body).hexdigest(),
            "traceparent": parent if TRACE_PARENT.fullmatch(parent) else "",
            "baggagePresent": "baggage" in headers,
            "ownerHeaderPresent": "X-Owner-ID" in headers,
            "upstreamStatus": None,
            "responseSha256": None,
            "replyDropped": False,
        }
        with self._lock:
            if len(self._requests) >= 64:
                raise ValueError("Import fixture observation budget exhausted")
            self._requests.append(record)
            return len(self._requests) - 1

    def observe_response(self, index, status, body):
        with self._lock:
            drop = self._drop_pending and status == 201
            if drop:
                self._drop_pending = False
            self._requests[index].update(upstreamStatus=status, responseSha256=hashlib.sha256(body).hexdigest(),
                                         replyDropped=drop)
            return drop

    def observe_list_stream(self, index, status, size, digest):
        with self._lock:
            self._requests[index].update(upstreamStatus=status, responseBytes=size, responseSha256=digest)

    def snapshot(self):
        with self._lock:
            return [dict(record) for record in self._requests]


class FleetRelay:
    def __init__(self, role, ca, certificate, private_key, *, body_fault=None, account_list=False, book_list=False):
        if ((account_list or book_list) and role != "metadata" or
                body_fault is not None and role not in {"metadata", "import-session-list"}):
            raise ValueError("Invalid relay fixture capabilities")
        import requests

        if role not in ("metadata", "authority", "import-create", "import-session-get", "import-session-list"):
            raise ValueError("Unknown relay role")
        self.role = role
        self._body_fault = body_fault
        self.targets = ServingTargets()
        self.token = TokenSlot()
        self.import_probe = ImportReplyProbe() if role in {"import-create", "import-session-get", "import-session-list"} else None
        self.counts = {"forwarded": 0, "diagnostic": 0}
        self.failures = []
        self.response_statuses = []
        self._lock = threading.Lock()
        self._session = requests.Session()
        self._session.trust_env = False
        self._session.verify = str(ca)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(certificate), str(private_key))
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(10)
                self.request = context.wrap_socket(self.request, server_side=True)
                super().setup()

            def log_message(self, *_):
                pass

            def do_GET(self):
                self.forward()

            def do_POST(self):
                self.forward()

            def reject(self, status):
                if relay.import_probe is None:
                    self.send_error(status)
                    return
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

            def stream_import_list(self, response, index, diagnostic):
                declared = response.headers.get("Content-Length", "")
                if (not declared.isascii() or not declared.isdecimal() or len(declared) > 9 or
                        not 0 < int(declared) <= IMPORT_LIST_FIXTURE_RESPONSE_LIMIT):
                    self.reject(502)
                    return

                self.send_response(response.status_code)
                for name in ("Content-Type", "Cache-Control", "X-Content-Type-Options"):
                    if name in response.headers:
                        self.send_header(name, response.headers[name])
                self.send_header("Content-Length", declared)
                self.end_headers()
                digest = hashlib.sha256()
                remaining = int(declared)
                while remaining:
                    chunk = response.raw.read(min(64 * 1024, remaining), decode_content=False)
                    if not chunk:
                        self.close_connection = True
                        return
                    digest.update(chunk)
                    remaining -= len(chunk)
                    if not remaining:
                        relay.import_probe.observe_list_stream(index, response.status_code, int(declared), digest.hexdigest())
                    self.wfile.write(chunk)
                with relay._lock:
                    relay.counts["forwarded"] += 1
                    relay.counts["diagnostic"] += int(diagnostic)
                    if len(relay.response_statuses) < 128:
                        relay.response_statuses.append(response.status_code)

            def forward(self):
                metadata = role == "metadata" and self.command == "GET" and read_path(self.path, account_list, book_list)
                authority = role == "authority" and self.command == "POST" and self.path == AUTHORITY_PATH
                create_import = role in {"import-create", "import-session-get"} and self.command == "POST" and import_create_path(self.path)
                get_import = role == "import-session-get" and self.command == "GET" and import_path(self.path, IMPORT_SESSION_GET_PATH)
                list_import = role == "import-session-list" and self.command == "GET" and import_list_path(self.path)
                import_request = create_import or get_import or list_import
                length = self.headers.get("Content-Length", "0")
                names = ("Authorization", "X-RefInvest-User-Delegation", "Content-Type", "Accept", "Cache-Control",
                         "traceparent", "tracestate", "baggage")
                if create_import:
                    names += ("Idempotency-Key", "Content-Length")
                if (not (metadata or authority or import_request) or len(length) > 10 or
                        not length.isascii() or not length.isdecimal() or int(length) > 8192 or
                        ((metadata or get_import or list_import) and int(length) != 0) or "Transfer-Encoding" in self.headers or
                        any(len(self.headers.get_all(name, [])) > 1 for name in names)):
                    self.reject(400)
                    return
                key = self.headers.get("Idempotency-Key", "")
                if (get_import or list_import) and "Idempotency-Key" in self.headers:
                    self.reject(400)
                    return
                if create_import:
                    if not key or not key.isascii() or len(key) > 128 or int(length) == 0:
                        self.reject(400)
                        return
                if import_request and not relay.import_probe.begin_request():
                    self.reject(503)
                    return
                body = self.rfile.read(int(length))
                if len(body) != int(length):
                    return
                committed = False
                try:
                    if import_request:
                        index = relay.import_probe.observe_request(key, body, self.headers, method=self.command)
                    label, origin, diagnostic = relay.targets.target()
                    headers = {name: self.headers[name] for name in names if name in self.headers}
                    headers["Connection"] = "close"
                    if import_request:
                        headers["Accept-Encoding"] = "identity"
                    with relay._session.request(self.command, origin + self.path, data=body or None, headers=headers,
                                                timeout=(2, 55 if list_import else 8), allow_redirects=False, stream=True) as response:
                        list_request = list_page_path(self.path, account_list, book_list)
                        limit = IMPORT_FIXTURE_RESPONSE_LIMIT if import_request or list_request else 8192
                        if import_request and response.headers.get("Content-Encoding", "identity").lower() != "identity":
                            self.reject(502)
                            return
                        list_fault = relay._body_fault.take() if list_import and response.status_code == 200 and relay._body_fault else None
                        if list_import and list_fault is None:
                            committed = True
                            self.stream_import_list(response, index, diagnostic)
                            return
                        payload = response.raw.read(limit + 1, decode_content=not import_request)
                        if len(payload) > limit:
                            self.reject(502)
                            return
                        with relay._lock:
                            relay.counts["forwarded"] += 1
                            relay.counts["diagnostic"] += int(diagnostic)
                            if len(relay.response_statuses) < 128:
                                relay.response_statuses.append(response.status_code)
                        if import_request and relay.import_probe.observe_response(index, response.status_code, payload):
                            self.close_connection = True
                            return
                        if metadata and response.status_code == 200:
                            relay.token.put(headers.get("X-RefInvest-User-Delegation"))
                        fault_eligible = metadata and (list_request or not (account_list or book_list))
                        fault = list_fault
                        if fault_eligible and response.status_code == 200 and relay._body_fault:
                            fault = relay._body_fault.take()
                        if fault:
                            self.protocol_version = fault.protocol
                        self.send_response(response.status_code)
                        for name in ("Content-Type", "Cache-Control", "X-Content-Type-Options"):
                            if name in response.headers:
                                self.send_header(name, response.headers[name])
                        framing = fault.headers(payload) if fault else {"Content-Length": str(len(payload))}
                        for name, value in framing.items():
                            self.send_header(name, value)
                        committed = True
                        self.end_headers()
                        if fault:
                            fault.write(self, payload)
                        else:
                            self.wfile.write(payload)
                except (requests.RequestException, OSError, ValueError) as error:
                    with relay._lock:
                        if len(relay.failures) < 16:
                            relay.failures.append(relay_failure(error))
                    if committed:
                        self.close_connection = True
                    else:
                        try:
                            self.reject(502)
                        except OSError:
                            pass

        class Server(ThreadingHTTPServer):
            daemon_threads = False

            def handle_error(self, *_):
                pass

        self._server = Server(("127.0.0.1", 0), Handler)
        self.origin = "https://127.0.0.1:" + str(self._server.server_port)
        self._thread = threading.Thread(target=self._server.serve_forever, name="fleet-" + role)
        self._thread.start()

    def failure_observations(self):
        with self._lock:
            return {"upstreamStatuses": list(self.response_statuses),
                    "failures": [[dict(item) for item in chain] for chain in self.failures]}

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)
        self._session.close()
        self.token.clear()
        if self._thread.is_alive():
            raise RuntimeError("Fixture relay did not stop")
