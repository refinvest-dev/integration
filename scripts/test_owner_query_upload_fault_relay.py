"""Verify that the fault hop can forward a prefix without accepting an incomplete upload."""
from io import BytesIO
import unittest

from owner_query_upload_fault_relay import REQUEST_LIMIT, UPLOAD_PATH, import_path, upload_chunks


class UploadFaultRelayTest(unittest.TestCase):
    def test_yields_complete_chunks_before_eof_and_rejects_truncation(self):
        body = upload_chunks(BytesIO(b"3\r\nabc\r\n2\r\nz"))
        self.assertEqual(b"abc", next(body))
        with self.assertRaises(OSError):
            next(body)

    def test_bound_covers_all_chunks_and_disallows_trailers(self):
        prefix = f"{REQUEST_LIMIT:x}\r\n".encode() + b"x" * REQUEST_LIMIT + b"\r\n"
        self.assertEqual([b"x" * REQUEST_LIMIT], list(upload_chunks(BytesIO(prefix + b"0\r\n\r\n"))))
        with self.assertRaises(OSError):
            list(upload_chunks(BytesIO(prefix + b"1\r\nx\r\n0\r\n\r\n")))
        with self.assertRaises(OSError):
            list(upload_chunks(BytesIO(b"1\r\nx\r\n0\r\nwire: fixture\r\n\r\n")))

    def test_only_canonical_upload_route_with_a_positive_int64_session(self):
        path = "/internal/trading-review/v1/import-sessions/{}/artifacts"
        self.assertTrue(import_path(path.format("9223372036854775807"), UPLOAD_PATH))
        for session in ("01", "%31", "9223372036854775808", "1/extra"):
            self.assertFalse(import_path(path.format(session), UPLOAD_PATH))
