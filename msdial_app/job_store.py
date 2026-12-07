"""Coalesced, atomic job snapshots. Serialization and I/O never hold the registry lock."""

import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path


def log_path(store, job_id):
    return (
        Path(store).parent
        / (Path(store).stem + ".logs")
        / (hashlib.sha256(str(job_id).encode()).hexdigest() + ".json")
    )


def bounded_log_tail(lines):
    result = []
    remaining = 65536
    for line in reversed(lines[-200:]):
        value = str(line)[-min(4096, remaining) :]
        result.append(value)
        remaining -= len(value)
        if remaining <= 0:
            break
    return list(reversed(result))


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix="." + path.name + "-", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(
                value, stream, ensure_ascii=False, separators=(",", ":"), default=str
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_logs(store, job_id):
    try:
        value = json.loads(log_path(store, job_id).read_text(encoding="utf-8"))
        return bounded_log_tail(value) if isinstance(value, list) else []
    except (OSError, ValueError):
        return []


class JobWriter:
    def __init__(self, path, snapshot, interval=3.0):
        self.path = Path(path)
        self.snapshot = snapshot
        self.interval = interval
        self.condition = threading.Condition()
        self.requested = 0
        self.saved = 0
        self.urgent = False
        self.error = None
        self.last_write = 0.0
        self.log_digests = {}
        self.thread = threading.Thread(
            target=self._run, name="job-store-writer", daemon=True
        )
        self.thread.start()

    def request(self, *, urgent=False):
        with self.condition:
            self.requested += 1
            self.urgent |= urgent
            self.condition.notify_all()

    def flush(self, timeout=60):
        with self.condition:
            target = self.requested
            if self.saved >= target:
                return
            self.urgent = True
            self.condition.notify_all()
            if not self.condition.wait_for(lambda: self.saved >= target, timeout):
                raise TimeoutError(
                    f"Job store final write did not complete: {self.error or self.path}"
                )

    def _run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.requested > self.saved)
                delay = max(0, self.last_write + self.interval - time.monotonic())
                if delay and not self.urgent:
                    self.condition.wait(delay)
                    continue
                generation = self.requested
                self.urgent = False
            try:
                jobs, logs = self.snapshot()
                # Logs first; an interrupted replacement cannot truncate either the old registry or its logs.
                for job_id, tail in logs.items():
                    digest = hashlib.sha256(
                        json.dumps(tail, ensure_ascii=False).encode()
                    ).hexdigest()
                    if self.log_digests.get(job_id) != digest:
                        atomic_json(log_path(self.path, job_id), tail)
                        self.log_digests[job_id] = digest
                atomic_json(self.path, {"schema": "msdial-job-store.v2", "jobs": jobs})
            except Exception as error:
                with self.condition:
                    self.error = error
                    self.last_write = time.monotonic()
                    self.condition.notify_all()
                continue
            with self.condition:
                self.saved = generation
                self.error = None
                self.last_write = time.monotonic()
                self.condition.notify_all()
