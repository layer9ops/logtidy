"""Unit tests for the watcher's decision logic and file renaming (no Docker needed).

    python3 -m unittest discover -s tests
"""
import datetime
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "watcher"))
import watcher  # noqa: E402


class FinalizerTest(unittest.TestCase):
    def setUp(self):
        self.done = []
        self.f = watcher.Finalizer(self.done.append, down_window=10, flush_grace=2)

    def test_stop_finalizes_after_the_window(self):
        self.f.on_event("die", "app", now=0)
        self.f.tick(9.9)
        self.assertEqual(self.done, [])
        self.f.tick(10)
        self.assertEqual(self.done, ["app"])

    def test_restart_within_the_window_keeps_the_file(self):
        self.f.on_event("die", "app", now=0)
        self.f.on_event("start", "app", now=3)
        self.f.tick(60)
        self.assertEqual(self.done, [])

    def test_removal_finalizes_after_flush_grace_only(self):
        self.f.on_event("die", "app", now=0)
        self.f.on_event("destroy", "app", now=0.5)
        self.f.tick(2.4)
        self.assertEqual(self.done, [])
        self.f.tick(2.5)
        self.assertEqual(self.done, ["app"])

    def test_each_container_is_independent(self):
        self.f.on_event("die", "a", now=0)
        self.f.on_event("die", "b", now=5)
        self.f.on_event("start", "b", now=6)
        self.f.tick(100)
        self.assertEqual(self.done, ["a"])

    def test_finalized_once(self):
        self.f.on_event("die", "app", now=0)
        self.f.tick(10)
        self.f.tick(20)
        self.assertEqual(self.done, ["app"])

    def test_next_deadline(self):
        self.assertIsNone(self.f.next_deadline())
        self.f.on_event("die", "a", now=0)
        self.f.on_event("destroy", "b", now=1)
        self.assertEqual(self.f.next_deadline(), 3)


class RenameTest(unittest.TestCase):
    def test_rename_and_collision(self):
        with tempfile.TemporaryDirectory() as d:
            t = datetime.datetime(2026, 3, 3, 21, 7, 45, tzinfo=datetime.timezone.utc)
            with open(os.path.join(d, "app.log"), "w") as f:
                f.write("x\n")
            p1 = watcher.rename_log("app", d, t)
            self.assertTrue(p1.endswith(os.path.join("archive", "app_2026_03_03_21_07_45.log")))
            with open(os.path.join(d, "app.log"), "w") as f:
                f.write("y\n")
            p2 = watcher.rename_log("app", d, t)
            self.assertTrue(p2.endswith(os.path.join("archive", "app_2026_03_03_21_07_45_1.log")))
            self.assertFalse(os.path.exists(os.path.join(d, "app.log")))

    def test_missing_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(watcher.rename_log("nope", d))


if __name__ == "__main__":
    unittest.main()
