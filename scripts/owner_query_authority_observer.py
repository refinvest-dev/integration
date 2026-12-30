"""Loopback TLS observation/fault hop; never supplies an authority verdict."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import ssl
import threading
from urllib.parse import urlsplit

PATH = "/internal/trading-review/v1/delegations/check"
BODY_LIMIT = 8192
# Well above what any scenario set asks; a run that reaches it is refused with 503.
RECORD_LIMIT = 2048
# Longer than the 30 seconds after which Go drops an idle connection, so Go never sends on one this hop is closing.
IDLE_SECONDS = 45


def checked_target(origin):
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or parsed.hostname != "127.0.0.1" or not parsed.port or
            parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("Observer requires a loopback HTTPS origin")
    return origin + PATH


class AuthorityObserver:
    def __init__(self, origin, ca, certificate, private_key):
        import requests

        self.target = checked_target(origin)
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.verify = str(ca)
        self.records = []
        self.failures = []
        self.connections = set()
        self.accepted = 0
        self.lock = threading.Lock()
        self.hold_next = False
        self.held = threading.Event()
        self.release = threading.Event()
        self.released_forward = threading.Event()
        observer = self

        class Handler(BaseHTTPRequestHandler):
            # Core keeps connections open, and so does this hop: Windows fails to open a new one now and then (10014).
            protocol_version = "HTTP/1.1"
            timeout = IDLE_SECONDS
            disable_nagle_algorithm = True

            def setup(self):
                super().setup()
                with observer.lock:
                    observer.connections.add(self.connection)
                    observer.accepted += 1

            def finish(self):
                with observer.lock:
                    observer.connections.discard(self.connection)
                super().finish()

            def log_message(self, *_):
                pass

            def do_POST(self):
                self.connection.settimeout(10)
                length = self.headers.get("Content-Length", "")
                if self.path != PATH or not length.isdecimal() or not 0 < int(length) <= BODY_LIMIT:
                    self.send_error(400)
                    return
                body = self.rfile.read(int(length))
                if len(body) != int(length):
                    self.close_connection = True
                    return
                self.connection.settimeout(IDLE_SECONDS)
                with observer.lock:
                    if len(observer.records) >= RECORD_LIMIT:
                        self.send_error(503)
                        return
                    observer.records.append({"parent": self.headers.get("traceparent", ""),
                                             "baggagePresent": "baggage" in self.headers})
                    held = observer.hold_next
                    observer.hold_next = False
                if held:
                    observer.held.set()
                    if not observer.release.wait(timeout=8):
                        self.send_error(503)
                        return
                    observer.released_forward.set()
                headers = {name: self.headers[name] for name in
                           ("Authorization", "Content-Type", "traceparent", "tracestate", "baggage") if name in self.headers}
                try:
                    with observer.session.post(observer.target, data=body, headers=headers,
                                               timeout=(2, 6), allow_redirects=False, stream=True) as response:
                        payload = response.raw.read(4097, decode_content=True)
                        if len(payload) > 4096:
                            self.send_error(502)
                            return
                        self.send_response(response.status_code)
                        for name in ("Content-Type", "Cache-Control"):
                            if name in response.headers:
                                self.send_header(name, response.headers[name])
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                except (requests.RequestException, OSError) as error:
                    with observer.lock:
                        observer.failures.append(type(error).__name__)
                    try:
                        self.send_error(502)
                    except OSError:
                        pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = False
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(certificate), str(private_key))
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.origin = "https://127.0.0.1:" + str(self.server.server_port)
        self.thread = threading.Thread(target=self.server.serve_forever, name="authority-observer")
        self.thread.start()

    def arm(self):
        with self.lock:
            self.held.clear()
            self.release.clear()
            self.released_forward.clear()
            self.hold_next = True

    def close(self):
        self.release.set()
        self.server.shutdown()
        with self.lock:
            idle = list(self.connections)
        for connection in idle:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.server.server_close()
        self.thread.join(timeout=3)
        self.session.close()
        if self.thread.is_alive():
            raise RuntimeError("Observer did not stop")
