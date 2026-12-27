"""One bounded background writer for gaze, task, and device records."""

from collections import Counter, deque
import json
import math
import os
from pathlib import Path
import queue
import threading
import time


class PrimaryLogError(RuntimeError):
    pass


def json_value(value):
    """Normalize SDK values on the writer thread; invalid floats become null."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if hasattr(value, "_asdict"):
        return json_value(value._asdict())
    if hasattr(value, "tolist"):
        return json_value(value.tolist())
    if hasattr(value, "__dict__"):
        return json_value(vars(value))
    return str(value)


class RecordingWriter:
    """Producers only enqueue. Serialization, flushing and fsync stay off the UI.

    A bounded queue and a durability deadline turn stalled storage into an
    explicit acquisition error, rather than losing samples or growing memory.
    """

    def __init__(self, path, *, sync_interval=0.25, max_records=8192,
                 max_unsaved_seconds=2.0):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.queue = queue.Queue(maxsize=max_records)
        self.sync_interval = sync_interval
        self.max_unsaved_seconds = max_unsaved_seconds
        self.error = None
        self.closed = False
        self.accepted = 0
        self.written = 0
        self.durable = 0
        self.counts = Counter()
        self.queue_peak = 0
        self.last_sync = time.perf_counter()
        self.pending_since = None
        self._pending = deque()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        # Fail early, before presentation, if the destination is unavailable.
        self.handle = self.path.open("x", encoding="utf-8", buffering=1024 * 1024)
        self.thread = threading.Thread(target=self._run, name="session-recording", daemon=True)
        self.thread.start()

    def check_health(self):
        if self.error:
            raise PrimaryLogError(f"Primary recording failed; the task must stop: {self.error}")
        if self.pending_since is not None and time.perf_counter() - self.pending_since > self.max_unsaved_seconds:
            self.error = "Storage has not made data durable within the recording deadline"
            raise PrimaryLogError(f"Primary recording stalled; the task must stop: {self.error}")

    def append_batch(self, records):
        self.check_health()
        if self.closed:
            raise PrimaryLogError("The primary recording is closed; the task must stop")
        if not records:
            return
        # Every producer uses the same queue, so JSON lines cannot interleave.
        with self._lock:
            if self.closed:
                raise PrimaryLogError("The primary recording is closed; the task must stop")
            try:
                self.queue.put_nowait(tuple(records))
            except queue.Full as exc:
                self.error = "Recording queue is full; storage cannot keep up"
                raise PrimaryLogError(self.error) from exc
            self.accepted += len(records)
            self._pending.append((self.accepted, time.perf_counter()))
            self.pending_since = self._pending[0][1]
            self.queue_peak = max(self.queue_peak, self.queue.qsize())

    def put(self, record):
        self.append_batch((record,))

    def checkpoint(self, timeout=3.0):
        """Validate startup/finish durability; never call in a timed interval."""
        target = self.accepted
        deadline = time.perf_counter() + timeout
        while self.durable < target:
            self.check_health()
            if time.perf_counter() >= deadline:
                raise PrimaryLogError("Recording checkpoint did not finish before its deadline")
            self._stop.wait(0.005)
        self.check_health()

    def _sync(self):
        self.handle.flush()
        os.fsync(self.handle.fileno())
        # Counters change atomically with enqueueing, but never hold this lock
        # during the disk operation itself.
        with self._lock:
            self.durable = self.written
            self.last_sync = time.perf_counter()
            while self._pending and self._pending[0][0] <= self.durable:
                self._pending.popleft()
            self.pending_since = self._pending[0][1] if self._pending else None

    def _run(self):
        try:
            while not self._stop.is_set() or not self.queue.empty():
                try:
                    batch = self.queue.get(timeout=min(0.05, self.sync_interval))
                except queue.Empty:
                    batch = ()
                if batch:
                    self.handle.write("".join(
                        json.dumps(json_value(record), ensure_ascii=False, allow_nan=False,
                                   separators=(",", ":")) + "\n" for record in batch))
                    self.written += len(batch)
                    self.counts.update(record.get("event_type", "unknown") for record in batch)
                if self.written != self.durable and time.perf_counter() - self.last_sync >= self.sync_interval:
                    self._sync()
            summary = {"event_type": "recording_summary", "storage": {
                "data_records": self.written, "record_counts": dict(self.counts),
                "queue_peak_batches": self.queue_peak, "sync_interval_s": self.sync_interval,
                "writer_error": self.error,
            }}
            self.handle.write(json.dumps(summary, separators=(",", ":")) + "\n")
            self.accepted += 1
            self.written += 1
            self.counts["recording_summary"] += 1
            self._sync()
        except Exception as exc:
            self.error = repr(exc)
        finally:
            try:
                self.handle.close()
            except OSError as exc:
                self.error = repr(exc)

    def close(self, timeout=15.0):
        if not self.closed:
            with self._lock:
                self.closed = True
                self._stop.set()
            self.thread.join(timeout)
        if self.thread.is_alive():
            self.error = "Recording writer did not finish within the shutdown deadline"
        self.check_health()

    def stats(self):
        return {"accepted_records": self.accepted, "written_records": self.written,
                "durable_records": self.durable, "queue_peak_batches": self.queue_peak,
                "writer_error": self.error, "sync_interval_s": self.sync_interval,
                "record_counts": dict(self.counts)}


class GazeSink:
    """Adapt the existing Tobii recorder without owning another file/thread."""

    def __init__(self, recording):
        self.recording = recording
        self.path = recording.path

    @property
    def written(self):
        return self.recording.counts["gaze"]

    @property
    def error(self):
        return self.recording.error

    def start(self):
        self.recording.check_health()

    def put(self, record):
        self.recording.put({"event_type": "gaze", **record})

    def stop(self):
        # Final draining is owned by the session, after all devices unsubscribe.
        self.recording.check_health()


def read_records(path):
    """Stream records; tolerate only an unfinished last line after a hard kill."""
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                # Older recorder copies occasionally used literal separators.
                for candidate in line.replace('}\\n{', '}\n{').splitlines():
                    if candidate.strip():
                        yield json.loads(candidate)
            except json.JSONDecodeError:
                if not line.endswith("\n") and handle.read(1) == "":
                    return
                raise
