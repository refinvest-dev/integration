"""Keep the synthetic PostgreSQL fault hop scoped and frame reads bounded."""
import socket
import struct
import unittest

from owner_query_upload_commit_relay import FRAME_LIMIT, fixture_startup, read_frame


class UploadCommitRelayTest(unittest.TestCase):
    def test_startup_requires_protocol_v3_and_exact_integration_database_and_schema(self):
        schema = "tnorm_aabbccddeeff"
        version = b"\x00\x03\x00\x00"
        parameters = b"user\x00fixture\x00database\x00refinvest_integration\x00search_path\x00tnorm_aabbccddeeff\x00\x00"
        self.assertTrue(fixture_startup(version + parameters, schema))
        for invalid in (
            version + parameters.replace(b"refinvest_integration", b"refinvest"),
            version + parameters.replace(schema.encode(), b"public"),
            version + parameters[:-1] + b"database\x00refinvest\x00\x00",
            version + parameters[:-1],
            b"\x04\xd2\x16\x2e",
        ):
            self.assertFalse(fixture_startup(invalid, schema))

    def test_rejects_unbounded_and_truncated_frontend_or_backend_frames(self):
        transmit, receive = socket.socketpair()
        with transmit, receive:
            transmit.sendall(b"C" + struct.pack("!I", 11) + b"COMMIT\x00")
            self.assertEqual((b"C", b"COMMIT\x00", b"C\x00\x00\x00\x0bCOMMIT\x00"), read_frame(receive))
            transmit.sendall(b"Q" + struct.pack("!I", FRAME_LIMIT + 1))
            with self.assertRaises(ValueError):
                read_frame(receive)
            transmit.sendall(b"Z" + struct.pack("!I", 5))
            transmit.shutdown(socket.SHUT_WR)
            with self.assertRaises(EOFError):
                read_frame(receive)
