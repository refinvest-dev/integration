"""Loopback PostgreSQL fault fixture for the synthetic artifact registration transaction."""
import ipaddress
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
import struct
from threading import Event, Lock, Thread


DATABASE = b"refinvest_integration"
MARKER = "refinvest integration artifact registration"
FRAME_LIMIT = 1024 * 1024


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError("PostgreSQL fixture connection closed")
        data.extend(chunk)
    return bytes(data)


def read_frame(sock, *, startup=False):
    kind = b"" if startup else read_exact(sock, 1)
    length = read_exact(sock, 4)
    size, = struct.unpack("!I", length)
    if not 4 <= size <= (8192 if startup else FRAME_LIMIT):
        raise ValueError("PostgreSQL fixture frame outside its byte limit")
    body = read_exact(sock, size - 4)
    return kind, body, kind + length + body


def fixture_startup(body, schema):
    if not body.startswith(b"\x00\x03\x00\x00") or not body.endswith(b"\x00\x00"):
        return False
    fields = body[4:-2].split(b"\x00")
    keys = fields[::2]
    if len(fields) % 2 != 0 or len(set(keys)) != len(keys):
        return False
    parameters = dict(zip(keys, fields[1::2]))
    return parameters.get(b"database") == DATABASE and parameters.get(b"search_path") == schema.encode("ascii")


def stop_socket(sock):
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()


class CommitFault:
    def __init__(self, mode):
        self.mode = mode
        self.reached = Event()
        self.release = Event()
        self.finished = Event()
        self.backend_pid = None
        self.outcome = None


class UploadCommitRelay:
    def __init__(self, host, port, schema):
        if not ipaddress.ip_address(host).is_loopback or not 0 < port < 65536:
            raise ValueError("PostgreSQL fixture requires a loopback database")
        self.lock = Lock()
        self.armed = None
        self.connections = set()
        self.closed = False
        relay = self

        class Handler(BaseRequestHandler):
            def handle(self):
                client = self.request
                upstream = None
                reader = None
                marker = Event()
                suppress_reply = Event()
                fault = None
                backend_pid = None

                def backend():
                    nonlocal backend_pid
                    commit_seen = False
                    try:
                        while True:
                            kind, body, packet = read_frame(upstream)
                            if kind == b"K" and len(body) >= 4:
                                backend_pid, = struct.unpack("!I", body[:4])
                            if kind == b"N" and b"M" + MARKER.encode("ascii") in body.split(b"\x00"):
                                marker.set()
                            if not suppress_reply.is_set():
                                if kind == b"Z" and body == b"I":
                                    marker.clear()
                                client.sendall(packet)
                                continue

                            if kind == b"C" and body == b"COMMIT\x00":
                                commit_seen = True
                            if kind == b"Z":
                                fault.outcome = "committed_reply_suppressed" if commit_seen and body == b"I" else "commit_unconfirmed"
                                fault.finished.set()
                                return
                    except (EOFError, OSError, ValueError):
                        return
                    finally:
                        stop_socket(client)
                        stop_socket(upstream)

                if not relay.track(client):
                    return
                try:
                    client.settimeout(8)
                    _, body, startup = read_frame(client, startup=True)
                    if not fixture_startup(body, schema):
                        return
                    upstream = socket.create_connection((host, port), timeout=5)
                    if not relay.track(upstream):
                        return
                    upstream.sendall(startup)
                    upstream.settimeout(None)
                    client.settimeout(None)
                    reader = Thread(target=backend, name="upload-commit-backend")
                    reader.start()
                    while True:
                        kind, body, packet = read_frame(client)
                        if kind == b"Q" and body.lower() == b"commit\x00" and marker.is_set():
                            fault = relay.claim()
                            if fault is not None:
                                fault.backend_pid = backend_pid
                                fault.reached.set()
                                if not fault.release.wait(12):
                                    fault.outcome = "fixture_release_timed_out"
                                    return
                                if fault.mode == "rollback":
                                    stop_socket(upstream)
                                    fault.outcome = "commit_not_forwarded"
                                    return
                                suppress_reply.set()
                        upstream.sendall(packet)
                except (EOFError, OSError, ValueError):
                    return
                finally:
                    stop_socket(client)
                    stop_socket(upstream)
                    if reader is not None:
                        reader.join()
                    relay.untrack(client, upstream)
                    if fault is not None:
                        fault.finished.set()

        class Server(ThreadingTCPServer):
            daemon_threads = False

            def handle_error(self, request, address):
                # The caller receives fixture state only, never PostgreSQL traffic or credentials.
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = Thread(target=self.server.serve_forever, name="upload-commit-relay")
        self.thread.start()

    def track(self, sock):
        with self.lock:
            if self.closed or len(self.connections) >= 24:
                return False
            self.connections.add(sock)
            return True

    def untrack(self, *sockets):
        with self.lock:
            for sock in sockets:
                self.connections.discard(sock)

    def arm(self, mode):
        if mode not in {"commit", "rollback"}:
            raise ValueError("Unknown PostgreSQL fixture fault")
        with self.lock:
            if self.armed is not None:
                raise ValueError("PostgreSQL fixture fault already armed")
            self.armed = CommitFault(mode)
            return self.armed

    def claim(self):
        with self.lock:
            fault, self.armed = self.armed, None
            return fault

    def close(self):
        with self.lock:
            self.closed = True
            sockets = list(self.connections)
        for sock in sockets:
            stop_socket(sock)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
