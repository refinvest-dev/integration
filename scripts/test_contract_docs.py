import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from context_docs import find_context_document, link_target_exists


class ContextDocumentTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.docs = Path(temporary.name).resolve() / "context" / "docs"
        self.write("DOMAIN.md")
        self.write("trading-review/TRADING_REVIEW.md")

    def write(self, name):
        path = self.docs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("content\n", encoding="utf-8")

    def test_finds_root_and_nested_documents(self):
        self.assertEqual(find_context_document(self.docs, "DOMAIN.md"), self.docs / "DOMAIN.md")
        self.assertEqual(find_context_document(self.docs, "TRADING_REVIEW.md"),
                         self.docs / "trading-review/TRADING_REVIEW.md")

    def test_missing_and_ambiguous_names_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            find_context_document(self.docs, "TRADING_ANALYTICS.md")
        self.write("archive/DOMAIN.md")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            find_context_document(self.docs, "DOMAIN.md")

    def test_link_to_a_moved_context_document_only(self):
        self.assertTrue(link_target_exists(self.docs / "DOMAIN.md"))
        self.assertTrue(link_target_exists(self.docs / "TRADING_REVIEW.md"))
        self.assertFalse(link_target_exists(self.docs / "MISSING.md"))
        self.assertFalse(link_target_exists(self.docs / "other" / "TRADING_REVIEW.md"))
        self.assertFalse(link_target_exists(self.docs.parent / "TRADING_REVIEW.md"))


if __name__ == "__main__":
    unittest.main()
