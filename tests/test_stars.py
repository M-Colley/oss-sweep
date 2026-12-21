from pathlib import Path
import tempfile
import unittest

from oss_sweep.stars import StarCheckpoint


class StarCheckpointTests(unittest.TestCase):
    def test_advance_keeps_a_checkpoint_saved_by_another_check(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StarCheckpoint(Path(directory) / "state")
            self.assertIsNone(store.load("User"))
            self.assertTrue(store.advance("User", None, {"start": "2026-12-20T10:00:00Z", "seen": ["owner/b", "owner/a"]}))
            saved = store.load("user")
            self.assertEqual(saved, {"start": "2026-12-20T10:00:00Z", "seen": ["owner/a", "owner/b"]})

            self.assertFalse(store.advance("USER", None, {"start": "2026-12-21T00:00:00Z", "seen": []}))
            self.assertEqual(store.load("user"), saved)
            self.assertTrue(store.advance("user", saved, {"start": "2026-12-21T00:00:00Z", "seen": []}))
            self.assertEqual(store.load("User")["start"], "2026-12-21T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
