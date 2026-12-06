import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from msdial_app.job_store import JobWriter, atomic_json, bounded_log_tail, read_logs


class JobStoreTests(unittest.TestCase):
    def test_slow_write_does_not_hold_the_job_lock_and_final_flush_is_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            lock = threading.Lock()
            state = {"job": {"status": "running"}}
            started = threading.Event()
            release = threading.Event()

            def snapshot():
                with lock:
                    return {key: dict(value) for key, value in state.items()}, {
                        "job": ["tail"]
                    }

            real = atomic_json

            def slow(target, value):
                if Path(target) == path:
                    started.set()
                    self.assertTrue(release.wait(5))
                real(target, value)

            writer = JobWriter(path, snapshot, interval=30)
            with patch("msdial_app.job_store.atomic_json", side_effect=slow):
                with lock:
                    writer.request()
                self.assertTrue(started.wait(5))
                self.assertTrue(lock.acquire(timeout=0.2))
                state["job"]["status"] = "completed"
                writer.request(urgent=True)
                lock.release()
                release.set()
                writer.flush(timeout=5)
            self.assertEqual(
                json.loads(path.read_text())["jobs"]["job"]["status"], "completed"
            )
            self.assertNotIn("logs", json.loads(path.read_text())["jobs"]["job"])
            self.assertEqual(read_logs(path, "job"), ["tail"])

    def test_failed_replacement_preserves_the_previous_complete_store(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            atomic_json(path, {"jobs": {"old": {}}})
            before = path.read_bytes()
            with patch(
                "msdial_app.job_store.os.replace",
                side_effect=OSError("simulated interruption"),
            ):
                with self.assertRaises(OSError):
                    atomic_json(path, {"jobs": {"new": {}}})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_logs_are_bounded_and_normal_updates_coalesce(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            tail = bounded_log_tail(["x" * 10000] * 2000)
            self.assertLessEqual(sum(map(len, tail)), 65536)
            writer = JobWriter(
                path,
                lambda: ({"job": {"status": "running"}}, {"job": tail}),
                interval=30,
            )
            writer.request()
            writer.flush()
            before = path.stat().st_mtime_ns
            for _ in range(100):
                writer.request()
            time.sleep(0.05)
            self.assertEqual(path.stat().st_mtime_ns, before)
            writer.flush()
            self.assertLess(path.stat().st_size, 1000)

    def test_legacy_embedded_logs_still_load(self):
        from msdial_app import server

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "old.json"
            atomic_json(
                path, {"jobs": {"old": {"status": "completed", "logs": ["old log"]}}}
            )
            with patch.object(server, "JOBS_FILE", path):
                self.assertEqual(
                    server._load_persisted_jobs()["old"]["logs"], ["old log"]
                )

    def test_cached_git_facts_are_ui_only(self):
        from msdial_app import workflow

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(workflow, "_CONSOLE_GIT_CACHE", {}),
            patch.object(
                workflow,
                "_read_console_git_state",
                side_effect=[{"head": "one"}, {"head": "two"}],
            ) as read,
        ):
            self.assertEqual(
                workflow.console_git_state(directory, use_cache=True)["head"], "one"
            )
            self.assertEqual(
                workflow.console_git_state(directory, use_cache=True)["head"], "one"
            )
            self.assertEqual(workflow.console_git_state(directory)["head"], "two")
            self.assertEqual(read.call_count, 2)
