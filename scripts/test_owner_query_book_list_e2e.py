"""Verify Book relay route isolation and the evidence assertions without services."""
import unittest

from owner_query_book_list_e2e import FIELDS, check_page
from owner_query_e2e import AcceptanceFailure
from owner_query_fleet_relay import FleetRelay, list_page_path, read_path


class BookListAcceptanceTest(unittest.TestCase):
    def test_relay_requires_book_selection_and_canonical_parent_and_query(self):
        path = "/internal/trading-review/v1/accounts/9223372036854775807/books?page=2147483647&size=100"
        self.assertFalse(read_path(path))
        self.assertFalse(read_path(path, account_list=True))
        self.assertTrue(list_page_path(path, book_list=True))
        for candidate in (path.replace("5807", "5808"), path.replace("/922", "/0922"),
                          path.replace("/922", "/%3922"), path.replace("/books", "/books/"),
                          path.replace("3647", "3648"), path.replace("100", "101"), path + "&size=1"):
            with self.subTest(candidate=candidate):
                self.assertFalse(read_path(candidate, book_list=True))
        self.assertFalse(read_path("/internal/trading-review/v1/accounts?page=0&size=20", book_list=True))
        with self.assertRaises(ValueError):
            FleetRelay("authority", None, None, None, book_list=True)

    def test_snapshot_requires_count_order_and_parent_in_the_same_page(self):
        def item(identity, parent="3"):
            return dict({field: "" for field in FIELDS}, id=identity, tradingAccountId=parent)

        page = {"items": [item("42"), item("41")], "page": 0, "size": 20, "total": 2}
        check_page(page, "3", ["42", "41"])
        for bad in (dict(page, total=1), dict(page, items=[item("42")]),
                    dict(page, items=[item("41"), item("42")]),
                    dict(page, items=[item("42"), item("41", "9")])):
            with self.subTest(page=bad), self.assertRaises(AcceptanceFailure):
                check_page(bad, "3", ["42", "41"])


if __name__ == "__main__":
    unittest.main()
