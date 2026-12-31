"""Unit tests for the watcher's decision logic and file renaming (no Docker needed).

    python3 -m unittest discover -s tests
"""
import datetime
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "watcher"))
import watcher  # noqa: E402


class FinalizerTest(unittest.TestCase):
    def setUp(self):
        self.done = []
        self.docker_says = False          # what running_now() answers
        self.f = watcher.Finalizer(self.done.append, lambda f: self.docker_says, down_window=10, flush_grace=2)
        self._out = redirect_stdout(io.StringIO())
        self._out.__enter__()

    def tearDown(self):
        self._out.__exit__(None, None, None)

    def ev(self, action, cid, now, file="app.log"):
        self.f.on_event(action, cid, file, now)

    # --- one container per file
    def test_stop_finalizes_after_the_window(self):
        self.ev("start", "a", 0)
        self.ev("die", "a", 1)
        self.f.tick(10.9)
        self.assertEqual(self.done, [])
        self.f.tick(11)
        self.assertEqual(self.done, ["app.log"])

    def test_restart_within_the_window_keeps_the_file(self):
        self.ev("die", "a", 0)
        self.ev("start", "a", 3)
        self.f.tick(60)
        self.assertEqual(self.done, [])

    def test_removal_finalizes_after_flush_grace_only(self):
        self.ev("start", "a", 0)
        self.ev("die", "a", 0)
        self.ev("destroy", "a", 0.5)
        self.f.tick(2.4)
        self.assertEqual(self.done, [])
        self.f.tick(2.5)
        self.assertEqual(self.done, ["app.log"])

    def test_die_and_destroy_finalize_once(self):
        self.ev("start", "a", 0)
        self.ev("die", "a", 1)
        self.ev("destroy", "a", 1.1)
        self.f.tick(5)
        self.f.tick(50)
        self.assertEqual(self.done, ["app.log"])

    def test_files_are_independent(self):
        self.ev("die", "a", 0, "a.log")
        self.ev("die", "b", 5, "b.log")
        self.ev("start", "b", 6, "b.log")
        self.f.tick(100)
        self.assertEqual(self.done, ["a.log"])

    # --- several containers writing to one file
    def test_group_stays_open_while_one_container_runs(self):
        for c in "abcd":
            self.ev("start", c, 0)
        for c in "abc":
            self.ev("die", c, 1)
        self.f.tick(100)
        self.assertEqual(self.done, [], "3 of 4 stopped: the file must stay open")
        self.ev("die", "d", 100)
        self.f.tick(110)
        self.assertEqual(self.done, ["app.log"])

    def test_group_members_restarting_keep_the_same_file(self):
        for c in "ab":
            self.ev("start", c, 0)
        self.ev("die", "a", 1)
        self.ev("start", "a", 50)
        self.ev("die", "b", 60)
        self.ev("start", "b", 65)
        self.f.tick(200)
        self.assertEqual(self.done, [])

    def test_removing_one_replica_while_another_runs_changes_nothing(self):
        for c in "ab":
            self.ev("start", c, 0)
        self.ev("die", "a", 1)
        self.ev("destroy", "a", 1)
        self.f.tick(100)
        self.assertEqual(self.done, [])

    def test_compose_down_of_a_group_uses_the_grace(self):
        for c in "ab":
            self.ev("start", c, 0)
        for c in "ab":
            self.ev("die", c, 1)
        for c in "ab":
            self.ev("destroy", c, 1.5)
        self.f.tick(3.4)
        self.assertEqual(self.done, [])
        self.f.tick(3.5)
        self.assertEqual(self.done, ["app.log"])

    def test_stopped_but_existing_member_keeps_the_window(self):
        for c in "ab":
            self.ev("start", c, 0)
        self.ev("die", "a", 1)
        self.ev("die", "b", 2)
        self.ev("destroy", "b", 2)        # "a" still exists and may be started again
        self.f.tick(11)
        self.assertEqual(self.done, [])
        self.f.tick(12)
        self.assertEqual(self.done, ["app.log"])

    # --- restart vs. recreate
    def test_recreate_within_the_grace_starts_a_new_file(self):
        self.ev("start", "old", 0)
        self.ev("die", "old", 10)
        self.ev("destroy", "old", 10.5, file="0123abcd_app.log")   # renamed by Compose first
        self.ev("start", "new", 11)
        self.assertEqual(self.done, ["app.log"], "old run finalized before the new one writes")
        self.f.tick(100)
        self.assertEqual(self.done, ["app.log"], "the new run's file stays open")

    def test_recreate_new_container_starts_before_the_old_one_is_removed(self):
        self.ev("start", "old", 0)
        self.ev("die", "old", 10)
        self.ev("start", "new", 11)
        self.assertEqual(self.done, ["app.log"])
        self.ev("destroy", "old", 12, file="0123abcd_app.log")
        self.f.tick(100)
        self.assertEqual(self.done, ["app.log"])

    def test_rolling_recreate_of_a_group_keeps_the_file(self):
        for c in "ab":
            self.ev("start", c, 0)
        self.ev("die", "a", 10)
        self.ev("destroy", "a", 10)
        self.ev("start", "a2", 11)           # "b" is still running
        self.f.tick(100)
        self.assertEqual(self.done, [])

    def test_first_start_of_a_new_container_finalizes_nothing(self):
        self.ev("start", "a", 0)
        self.assertEqual(self.done, [])

    # --- safety
    def test_recheck_before_finalizing(self):
        self.ev("die", "a", 0)
        self.docker_says = True           # e.g. a start event we have not processed yet
        self.f.tick(10)
        self.assertEqual(self.done, [])
        self.assertIsNone(self.f.next_deadline())

    def test_docker_api_failure_never_counts_as_stopped(self):
        self.ev("die", "a", 0)
        self.docker_says = None
        self.f.tick(10)
        self.assertEqual(self.done, [])
        self.assertEqual(self.f.next_deadline(), 20, "retried after another window")
        self.docker_says = False
        self.f.tick(20)
        self.assertEqual(self.done, ["app.log"])

    def test_sync_after_reconnect(self):
        self.ev("start", "a", 0, "a.log")
        self.ev("start", "b", 0, "b.log")
        self.ev("start", "c", 0, "c.log")
        self.ev("die", "c", 1, "c.log")
        # while disconnected: "a" stopped, "b" was removed, "c" started again
        self.f.sync([("a", "a.log", False), ("c", "c.log", True)], now=100)
        self.f.tick(102)
        self.assertEqual(self.done, ["b.log"])
        self.f.tick(110)
        self.assertEqual(sorted(self.done), ["a.log", "b.log"])

    def test_next_deadline(self):
        self.assertIsNone(self.f.next_deadline())
        self.ev("die", "a", 0, "a.log")
        self.ev("destroy", "b", 1, "b.log")
        self.assertEqual(self.f.next_deadline(), 3)


class FileForTest(unittest.TestCase):
    def test_default_is_container_name(self):
        self.assertEqual(watcher.file_for("/app-1"), "app-1.log")

    def test_label_groups(self):
        self.assertEqual(watcher.file_for("/svc-2", {"logtidy.file": "svc"}), "svc.log")
        self.assertEqual(watcher.file_for("x", {"logtidy.file": "svc.log"}), "svc.log")

    def test_unsafe_characters(self):
        self.assertEqual(watcher.file_for("x", {"logtidy.file": "../a b"}), ".._a_b.log")


class RenameTest(unittest.TestCase):
    def test_rename_and_collision(self):
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()):
            t = datetime.datetime(2026, 3, 3, 21, 7, 45, tzinfo=datetime.timezone.utc)
            with open(os.path.join(d, "app.log"), "w") as f:
                f.write("x\n")
            p1 = watcher.rename_log("app.log", d, t)
            self.assertTrue(p1.endswith(os.path.join("archive", "app_2026_03_03_21_07_45.log")))
            with open(os.path.join(d, "app.log"), "w") as f:
                f.write("y\n")
            p2 = watcher.rename_log("app.log", d, t)
            self.assertTrue(p2.endswith(os.path.join("archive", "app_2026_03_03_21_07_45_1.log")))
            self.assertFalse(os.path.exists(os.path.join(d, "app.log")))

    def test_missing_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(watcher.rename_log("nope.log", d))


if __name__ == "__main__":
    unittest.main()
