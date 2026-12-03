"""Fleet guards: stdlib-only, no service or listener is started."""
import hashlib
from http.client import HTTPMessage
import json
import unittest

from owner_query_fleet_relay import (
    IMPORT_SESSION_GET_PATH, ImportReplyProbe, ServingTargets, TokenSlot,
    import_create_path, import_list_path, import_path, loopback_origin,
)
from owner_query_fleet_scenarios import renewed_probe_claims


class FleetSafetyTest(unittest.TestCase):
    def test_import_session_get_uses_a_bounded_path_and_no_command_key(self):
        prefix = "/internal/trading-review/v1/import-sessions/"
        self.assertTrue(import_path(prefix + "9223372036854775807", IMPORT_SESSION_GET_PATH))
        for segment in ("0", "01", "9223372036854775808", "1/quality-report", "1?owner=1"):
            self.assertFalse(import_path(prefix + segment, IMPORT_SESSION_GET_PATH))
        probe = ImportReplyProbe()
        at = probe.observe_request("", b"", {}, method="GET")
        self.assertFalse(probe.observe_response(at, 200, b"{}"))
        self.assertEqual(probe.snapshot()[0]["method"], "GET")
        self.assertIsNone(probe.snapshot()[0]["keySha256"])

    def test_import_route_requires_an_exact_canonical_book_id(self):
        for book in ("1", "9223372036854775807"):
            self.assertTrue(import_create_path(f"/internal/trading-review/v1/books/{book}/imports"))
        for book in ("0", "01", "%31", "-1", "9223372036854775808", "1/2"):
            self.assertFalse(import_create_path(f"/internal/trading-review/v1/books/{book}/imports"))
        self.assertFalse(import_create_path("/internal/trading-review/v1/books/1/imports?new=1"))

    def test_import_list_confines_whitelisted_page_path_and_retains_only_digest(self):
        path = "/internal/trading-review/v1/books/9223372036854775807/imports"
        self.assertTrue(import_list_path(path + "?page=2147483647&size=100"))
        for suffix in ("", "?page=2147483648&size=100", "?page=1&size=101", "?size=10&page=1",
                       "?page=01&size=10", "?page=0&size=1&owner=1"):
            self.assertFalse(import_list_path(path + suffix))
        self.assertFalse(import_list_path(path.replace("5807", "5808") + "?page=0&size=1"))
        probe = ImportReplyProbe()
        index = probe.observe_request("", b"", {}, method="GET")
        probe.observe_list_stream(index, 200, 90000000, "a" * 64)
        record = probe.snapshot()[0]
        self.assertEqual((90000000, "a" * 64), (record["responseBytes"], record["responseSha256"]))
        self.assertIsNone(record["keySha256"])

    def test_import_probe_loses_one_success_and_keeps_only_byte_evidence(self):
        probe = ImportReplyProbe()
        probe.arm_drop()
        with self.assertRaises(ValueError):
            probe.arm_drop()
        headers = HTTPMessage()
        headers["Authorization"] = "Bearer secret-fixture-credential"
        headers["traceparent"] = "invalid trace with private bytes"
        headers["baggage"] = "private=fixture"
        headers["X-Owner-ID"] = "synthetic-owner"
        key = "private-fixture-key"
        body = b'{"clientRequestReference":"private fixture content"}'

        failed = probe.observe_request(key, body, headers)
        self.assertFalse(probe.observe_response(failed, 503, b'{"code":"AUTHORITY_UNAVAILABLE"}'))
        lost = probe.observe_request(key, body, headers)
        self.assertTrue(probe.observe_response(lost, 201, b'{ "id":"9", "status":"RECEIVED" }'))
        retry = probe.observe_request(key, body, headers)
        current = b'{ "id":"9", "status":"VALIDATING" }'
        self.assertFalse(probe.observe_response(retry, 201, current))

        records = probe.snapshot()
        self.assertEqual([503, 201, 201], [r["upstreamStatus"] for r in records])
        self.assertEqual([False, True, False], [r["replyDropped"] for r in records])
        self.assertEqual(records[lost]["keySha256"], records[retry]["keySha256"])
        self.assertEqual(records[lost]["requestSha256"], records[retry]["requestSha256"])
        self.assertEqual(hashlib.sha256(current).hexdigest(), records[retry]["responseSha256"])
        self.assertTrue(records[retry]["baggagePresent"] and records[retry]["ownerHeaderPresent"])
        self.assertEqual("", records[retry]["traceparent"])
        for private in (key, "private fixture content", "secret-fixture-credential", "private bytes", "synthetic-owner"):
            self.assertNotIn(private, json.dumps(records))

    def test_retired_key_probe_renews_the_entire_time_profile_without_changing_identity(self):
        source = {"iat": 100, "nbf": 100, "exp": 160, "jti": "previous", "sub": "synthetic", "scope": "fixed"}
        probe = renewed_probe_claims(source, 500, "fresh")
        self.assertEqual(500, probe["iat"])
        self.assertEqual(probe["iat"], probe["nbf"])
        self.assertEqual(60, probe["exp"] - probe["iat"])
        self.assertEqual("fresh", probe["jti"])
        self.assertEqual((source["sub"], source["scope"]), (probe["sub"], probe["scope"]))
        self.assertEqual((100, 100, 160), (source["iat"], source["nbf"], source["exp"]))

    def test_forwarding_targets_cannot_escape_loopback_or_add_paths(self):
        self.assertEqual("https://127.0.0.1:1234", loopback_origin("https://127.0.0.1:1234"))
        for origin in ("http://127.0.0.1:1", "https://localhost:1", "https://example.invalid:443",
                       "https://127.0.0.1:1/", "https://a@127.0.0.1:1", "https://127.0.0.1:1?x=1"):
            with self.assertRaises(ValueError):
                loopback_origin(origin)

    def test_unconfirmed_node_is_never_selected_as_serving_even_when_registered(self):
        targets = ServingTargets()
        targets.register("go-a", "https://127.0.0.1:1")
        targets.register("go-b", "https://127.0.0.1:2")
        targets.confirm("go-a")
        targets.select("go-a")
        with self.assertRaises(ValueError):
            targets.select("go-b")
        targets.select("go-b", diagnostic=True)
        self.assertEqual(("go-b", "https://127.0.0.1:2", True), targets.target())
        targets.exclude("go-b")
        self.assertEqual("go-a", targets.target()[0])
        targets.exclude("go-a")
        with self.assertRaises(ValueError):
            targets.target()

    def test_confirmation_applies_to_known_node_and_duplicate_identity_is_rejected(self):
        targets = ServingTargets()
        with self.assertRaises(ValueError):
            targets.confirm("go-a")
        targets.register("core-a", "https://127.0.0.1:1")
        with self.assertRaises(ValueError):
            targets.register("core-a", "https://127.0.0.1:2")
        with self.assertRaises(ValueError):
            targets.register("arbitrary", "https://127.0.0.1:3")

    def test_delegation_slot_is_bounded_redacted_and_clearable(self):
        slot = TokenSlot()
        slot.put("synthetic-private-delegation")
        self.assertNotIn(slot.peek(), repr(slot))
        slot.put("x" * 4097)
        self.assertIsNone(slot.peek())
        slot.put("synthetic-private-delegation")
        slot.clear()
        self.assertIsNone(slot.peek())


if __name__ == "__main__":
    unittest.main()
