"""Local TLS fault hop for small synthetic uploads to one fixed Go origin."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import ssl
from threading import Condition, Thread

from owner_query_fleet_relay import import_path, loopback_origin


UPLOAD_PATH = re.compile(r"/internal/trading-review/v1/import-sessions/([1-9][0-9]{0,18})/artifacts")
MEDIA_TYPE = "multipart/form-data; boundary=integration-upload-095"
REQUEST_LIMIT = 8192
RESPONSE_LIMIT = 16 * 1024
UPSTREAM_READ_TIMEOUT = 20
REQUEST_HEADERS = ("Authorization", "X-RefInvest-User-Delegation", "Idempotency-Key", "Content-Type",
                   "Accept", "Cache-Control", "traceparent", "tracestate")


def upload_chunks(stream):
    remaining = REQUEST_LIMIT
    while True:
        size_line = stream.readline(12)
        if not re.fullmatch(rb"[0-9a-fA-F]{1,8}\r\n", size_line):
            raise OSError("Incomplete or invalid upload chunk")
        size = int(size_line[:-2], 16)
        if size > remaining:
            raise OSError("Upload fault fixture exceeds its body limit")
        chunk = stream.read(size)
        if len(chunk) != size or stream.read(2) != b"\r\n":
            raise OSError("Incomplete upload chunk or unexpected trailer")
        if size == 0:
            return
        remaining -= size
        yield chunk


class UploadFaultRelay:
    def __init__(self, go_origin, ca, certificate, key):
        import requests

        origin = loopback_origin(go_origin)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(certificate), str(key))
        self.condition = Condition()
        self.events = []
        self.started = 0
        self.drop_next_success = False
        relay = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                self.request.settimeout(12)
                self.request = context.wrap_socket(self.request, server_side=True)
                super().setup()

            def finish(self):
                try:
                    super().finish()
                finally:
                    # TLS wraps the accepted socket. The server still owns the original handle.
                    self.request.close()

            def log_message(self, *_):
                pass

            def do_POST(self):
                self.close_connection = True
                if (not import_path(self.path, UPLOAD_PATH) or self.headers.get_all("Transfer-Encoding") != ["chunked"] or
                        "Content-Length" in self.headers or self.headers.get_all("Content-Type") != [MEDIA_TYPE] or
                        any(len(self.headers.get_all(name, [])) > 1 for name in REQUEST_HEADERS)):
                    return
                with relay.condition:
                    if relay.started >= 16:
                        return
                    relay.started += 1
                    request_number = relay.started
                headers = {name: self.headers[name] for name in REQUEST_HEADERS if name in self.headers}

                def body():
                    first = True
                    try:
                        for chunk in upload_chunks(self.rfile):
                            yield chunk
                            if first:
                                relay.record(request_number, "prefix-forwarded")
                                first = False
                    except OSError:
                        relay.record(request_number, "request-aborted")
                        raise

                try:
                    with requests.Session() as client:
                        client.trust_env = False
                        with client.post(origin + self.path, data=body(), headers=headers, verify=str(ca),
                                         stream=True, allow_redirects=False, timeout=(3, UPSTREAM_READ_TIMEOUT)) as response:
                            payload = response.raw.read(RESPONSE_LIMIT + 1, decode_content=False)
                            if not payload or len(payload) > RESPONSE_LIMIT:
                                return
                            with relay.condition:
                                drop = response.status_code == 201 and relay.drop_next_success
                                if drop:
                                    relay.drop_next_success = False
                            relay.record(request_number, "response-dropped" if drop else "response", response.status_code)
                            if drop:
                                return
                            self.send_response(response.status_code)
                            for name in ("Content-Type", "Cache-Control"):
                                if name in response.headers:
                                    self.send_header(name, response.headers[name])
                            self.send_header("Content-Length", str(len(payload)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(payload)
                except (OSError, requests.RequestException):
                    relay.record(request_number, "transport-ended")

        class Server(ThreadingHTTPServer):
            daemon_threads = False

            def handle_error(self, request, address):
                # Sanitize fixture TLS and client disconnects. Scenario assertions own the verdict.
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.origin = f"https://127.0.0.1:{self.server.server_port}"
        self.thread = Thread(target=self.server.serve_forever, name="upload-fault-relay")
        self.thread.start()

    def record(self, number, event, status=None):
        with self.condition:
            self.events.append({"request": number, "event": event, "status": status})
            self.condition.notify_all()

    def arm_response_loss(self):
        with self.condition:
            if self.drop_next_success:
                raise ValueError("Response loss is already armed")
            self.drop_next_success = True

    def wait_event(self, number, event, timeout=5):
        with self.condition:
            return self.condition.wait_for(
                lambda: any(row["request"] == number and row["event"] == event for row in self.events), timeout=timeout,
            )

    def snapshot(self):
        with self.condition:
            return {"started": self.started, "events": list(self.events)}

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
