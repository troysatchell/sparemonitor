import tempfile
import unittest
from pathlib import Path

from mindboard.browser_bridge import WebHistoryStore


class TestWebHistoryStore(unittest.TestCase):
    def test_record_dedup_title_and_remove(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "browser-history.json"
            store = WebHistoryStore(p)

            self.assertEqual(store.list_entries(), [])

            # Skips blank/search/oauth URLs
            self.assertIsNone(store.record("about:blank", "New Tab"))
            self.assertIsNone(store.record("https://www.google.com/search?q=test", "test - Google Search"))
            self.assertIsNone(store.record("https://accounts.google.com/v3/signin/identifier", "Sign in"))

            # Records real site and keeps best title
            rec1 = store.record("github.com", "", typed=True)
            self.assertIsNotNone(rec1)
            self.assertEqual(rec1["url"], "https://github.com/")
            self.assertEqual(rec1["typed"], 1)
            self.assertEqual(rec1["visits"], 1)

            rec2 = store.record("https://github.com", "GitHub · Build and ship software", typed=False)
            self.assertIsNotNone(rec2)
            self.assertEqual(rec2["title"], "GitHub · Build and ship software")
            self.assertEqual(rec2["typed"], 1)

            # Generic title does not overwrite a real title
            rec3 = store.record("https://github.com/", "github.com", typed=False)
            self.assertEqual(rec3["title"], "GitHub · Build and ship software")

            # Localhost ports are remembered cleanly
            loc = store.record("localhost:3000/dashboard", "App Dashboard", typed=True)
            self.assertIsNotNone(loc)
            self.assertEqual(loc["url"], "http://localhost:3000/dashboard")

            # Reload from disk in a fresh instance
            store2 = WebHistoryStore(p)
            entries = store2.list_entries()
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[0]["url"], "http://localhost:3000/dashboard")

            # Remove works
            self.assertTrue(store2.remove("https://github.com/"))
            self.assertEqual(len(store2.list_entries()), 1)

            # Clear works
            store2.clear()
            self.assertEqual(store2.list_entries(), [])


if __name__ == "__main__":
    unittest.main()
