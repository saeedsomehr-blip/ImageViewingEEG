"""Low-priority eye XLSX export in an independent, hidden Python process.

The durable recording is the transport: presentation and SDK callbacks never
send export messages. Only startup, finish and cancellation use anonymous pipes.
"""

import argparse
from collections import deque
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


class BackgroundEyeExport:
    def __init__(self, recording_path, output_path, options):
        self.recording_path = Path(recording_path)
        self.output_path = Path(output_path)
        self.options = options
        self.process = None
        self.ready = threading.Event()
        self.finished = threading.Event()
        self.progress = {"rows": 0}
        self.result = None
        self._messages = deque(maxlen=5)
        self._watcher = None

    def start(self, timeout=10.0):
        try:
            flags = 0
            if os.name == "nt":
                flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
            executable = Path(sys.executable)
            if executable.name.lower() == "pythonw.exe" and executable.with_name("python.exe").is_file():
                executable = executable.with_name("python.exe")
            self.process = subprocess.Popen(
                [str(executable), "-X", "utf8", "-B", "-u", str(Path(__file__).resolve()),
                 "--recording", str(self.recording_path.resolve()),
                 "--output", str(self.output_path.resolve())],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", creationflags=flags,
                cwd=Path(__file__).resolve().parent,
            )
            self._watcher = threading.Thread(target=self._watch, name="eye-export-status", daemon=True)
            self._watcher.start()
            self._send({"command": "start", "options": self.options})
            if not self.ready.wait(timeout) or (self.result and self.result.get("type") == "error"):
                raise RuntimeError((self.result or {}).get("error", "Eye exporter startup timed out"))
            # The experiment's existing finalizer closes the recording first.
            # A separate atexit abort would run before it and discard useful
            # export work. Parent pipe EOF handles an unclean parent exit.
            return True
        except Exception as exc:
            self.abort()
            self.result = {"type": "error", "error": str(exc)}
            self.ready.set()
            self.finished.set()
            return False

    def _send(self, message):
        if self.process is None or self.process.stdin is None:
            return
        self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def _watch(self):
        for line in self.process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                self._messages.append(line.strip())
                continue
            kind = message.get("type")
            if kind == "ready":
                self.ready.set()
            elif kind == "progress":
                self.progress = message
            elif kind in ("done", "error"):
                self.result = message
        self.process.wait()
        self.process.stdout.close()
        if self.result is None:
            self.result = {"type": "error", "error": "Eye exporter exited: " + " ".join(self._messages)}
        self.ready.set()
        self.finished.set()

    def finish(self, expected_samples, timeout=30.0):
        started = time.perf_counter()
        try:
            self._send({"command": "finish"})
        except (OSError, ValueError):
            pass  # A completed or failed child may already have closed stdin.
        if not self.finished.wait(timeout):
            self.abort()
            self.result = {"type": "error", "error": "Eye exporter finish timed out"}
        result = self.result or {"type": "error", "error": "Eye exporter did not return a result"}
        result["finish_wait_s"] = time.perf_counter() - started
        if result.get("type") == "done" and result.get("rows") != expected_samples:
            result.update(type="error", error="Eye export row count differs from the primary recording")
        self.result = result
        self._close_input()
        return result.get("type") == "done"

    def _close_input(self):
        if self.process is not None and self.process.stdin is not None:
            try:
                self.process.stdin.close()
            except (OSError, ValueError):
                pass

    def abort(self):
        if self.process is None or self.process.poll() is not None:
            self._close_input()
            return
        try:
            self._send({"command": "abort"})
        except (OSError, ValueError):
            pass
        try:
            self.process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=2.0)
        self._close_input()


class ExportCancelled(RuntimeError):
    pass


class Control:
    def __init__(self):
        self.abort = threading.Event()
        self.finishing = threading.Event()
        self.changed = threading.Event()

    def read(self):
        for line in sys.stdin:
            command = json.loads(line).get("command")
            if command == "abort":
                self.abort.set()
            elif command == "finish":
                self.finishing.set()
            self.changed.set()
        # Loss of the parent must not leave an orphan tailing forever.
        self.abort.set()
        self.changed.set()


class LiveRecording:
    """Two bounded-memory cursors: scan metadata ahead, then convert safe rows.

    An image-offset update or question-response checkpoint is queued by the
    task before it can present another image. Everything before that byte
    offset therefore has enough context to classify. Gaze is buffered in the
    existing log, rather than in another queue or an extra file.
    """

    def __init__(self, path, control, options):
        from task_storage import SessionStore
        from tobii_recording import StudioTaskContext
        self.path = path
        self.control = control
        self.options = options
        self.model = SessionStore.__new__(SessionStore)
        self.model.rows, self.model.trials, self.model.session = {}, {}, {}
        self.model.manifest, self.model.devices, self.model.trigger_rows = {}, {}, []
        self.context = StudioTaskContext([], {}, options["screen_size"], options["recording_start_system_us"])
        self.complete = False
        self.expected_samples = None
        self.rows = 0
        self.rows_before_finish = 0
        self.shared_strings = [""]
        self.checkpoint_complete = None

    def enrich(self, record):
        return self.context.enrich(record)

    @staticmethod
    def checkpoint(record):
        kind = record["event_type"]
        if kind == "trial_snapshot":
            trial = record["trial"]
            return (trial.get("image_offset_perf_ns") is not None
                    or trial.get("image_offset_tobii_us") is not None
                    or trial.get("trial_status") in ("complete", "aborted", "failed"))
        if kind == "rows_snapshot":
            return any(row.get("question_page") in (1, 2) for row in record["rows"])
        return kind == "recording_summary"

    def records(self):
        from tobii_recording import StudioTaskContext
        with self.path.open("rb") as scan, self.path.open("rb") as samples:
            while not self.complete:
                if self.control.abort.is_set():
                    raise ExportCancelled("Eye export cancelled")
                start = scan.tell()
                line = scan.readline()
                if not line.endswith(b"\n"):
                    scan.seek(start)
                    if self.control.finishing.is_set():
                        # Finish may arrive just after readline observed an
                        # earlier EOF. Re-read after that synchronization.
                        line = scan.readline()
                        if not line.endswith(b"\n"):
                            raise RuntimeError("Primary recording ended without its final count summary")
                    else:
                        self.control.changed.wait(0.02)
                        self.control.changed.clear()
                        continue
                # Gaze payloads are decoded only once, by the sample cursor.
                if line.startswith(b'{"event_type":"gaze",'):
                    continue
                record = json.loads(line)
                if record["event_type"] == "gaze":
                    continue
                self.model.apply(record)
                if record["event_type"] == "recording_summary":
                    storage = record["storage"]
                    if storage.get("writer_error"):
                        raise RuntimeError("Primary recording reported an acquisition error")
                    self.expected_samples = storage["record_counts"].get("gaze", 0)
                    self.complete = True
                if not self.checkpoint(record):
                    continue
                self.context = StudioTaskContext(list(self.model.trials.values()), self.model.manifest,
                                                self.options["screen_size"],
                                                self.options["recording_start_system_us"])
                boundary = scan.tell()
                while samples.tell() < boundary:
                    if self.control.abort.is_set():
                        raise ExportCancelled("Eye export cancelled")
                    sample = json.loads(samples.readline())
                    if sample["event_type"] == "gaze":
                        self.rows += 1
                        if not self.complete and not self.control.finishing.is_set():
                            self.rows_before_finish += 1
                        yield sample
                if self.checkpoint_complete is not None:
                    self.checkpoint_complete(self.rows)
            if self.rows != self.expected_samples:
                raise RuntimeError(f"Exported {self.rows} gaze rows; primary recording has {self.expected_samples}")
            devices = self.model.devices
            begin = devices.get("recording_start_system_us")
            end = devices.get("recording_stop_system_us")
            if begin is not None and end is not None:
                self.shared_strings[0] = str((end - begin) / 1000)


def report(message):
    try:
        print(json.dumps(message, separators=(",", ":")), flush=True)
    except BrokenPipeError:
        pass


def run_worker(recording_path, output_path):
    # This script never imports the experiment launcher, PsychoPy, or the SDK.
    if os.name != "nt":
        try:
            os.nice(10)
        except OSError:
            pass
    initial = json.loads(sys.stdin.readline())
    options = initial["options"]
    control = Control()
    threading.Thread(target=control.read, name="eye-export-control", daemon=True).start()
    created = False
    try:
        from itertools import chain
        from tobii_recording import STUDIO_FIELDS, iter_studio_rows
        from xlsx_output import SharedString, write_xlsx
        live = LiveRecording(recording_path, control, options)
        live.checkpoint_complete = lambda rows: report({"type": "progress", "rows": rows})
        options["recording_duration"] = SharedString(0)
        last_cpu, last_wall = time.process_time(), time.perf_counter()
        last_report = last_wall

        def opened():
            nonlocal created
            created = True
            report({"type": "ready", "pid": os.getpid()})

        def progress(rows):
            nonlocal last_cpu, last_wall, last_report
            now = time.perf_counter()
            if now - last_report >= 0.25:
                report({"type": "progress", "rows": rows})
                last_report = now
            if not live.complete and not control.finishing.is_set():
                # Limit conversion to about 20% of one CPU during acquisition.
                # The recording writer has no dependency on this callback.
                wait = (time.process_time() - last_cpu) / 0.20 - (now - last_wall)
                deadline = time.perf_counter() + max(0, wait)
                while time.perf_counter() < deadline and not control.finishing.is_set():
                    if control.abort.is_set():
                        raise ExportCancelled("Eye export cancelled")
                    control.changed.wait(min(deadline - time.perf_counter(), 0.05))
                    control.changed.clear()
            last_cpu, last_wall = time.process_time(), time.perf_counter()

        rows = iter_studio_rows(recording_path, **options, record_iter=live.records(), context=live)
        write_xlsx(output_path, [("Data", chain([STUDIO_FIELDS], rows))],
                   shared_strings=live.shared_strings, on_open=opened, on_rows_flushed=progress)
        report({"type": "done", "rows": live.rows, "rows_before_finish": live.rows_before_finish,
                "pid": os.getpid()})
        return 0
    except Exception as exc:
        if created:
            # Never present an incomplete derived workbook as a successful export.
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass
        report({"type": "error", "error": str(exc), "pid": os.getpid()})
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Background eye workbook exporter")
    parser.add_argument("--recording", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    raise SystemExit(run_worker(arguments.recording, arguments.output))
