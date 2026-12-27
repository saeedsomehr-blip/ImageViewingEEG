import json
import threading
import time

import pytest

from recording_storage import PrimaryLogError, RecordingWriter, read_records


def test_disk_sync_runs_in_background_and_never_blocks_producers(monkeypatch, tmp_path):
    entered, release = threading.Event(), threading.Event()
    original_sync = RecordingWriter._sync

    def slow_sync(writer):
        assert threading.current_thread() is not threading.main_thread()
        entered.set()
        assert release.wait(2)
        original_sync(writer)

    monkeypatch.setattr(RecordingWriter, "_sync", slow_sync)
    writer = RecordingWriter(tmp_path / "run_recording.jsonl", sync_interval=0.005)
    try:
        writer.put({"event_type": "task", "index": -1})
        assert entered.wait(1)
        started = time.perf_counter()
        for index in range(500):
            writer.put({"event_type": "gaze", "index": index})
        assert time.perf_counter() - started < 0.2
        assert not release.is_set(), "Enqueuing must not wait for disk completion"
    finally:
        release.set()
        writer.close()
    assert len(list(read_records(writer.path))) == 502
    assert writer.accepted == writer.written == writer.durable == 502


def test_mixed_producers_preserve_every_record_and_sanitize_invalid_sdk_values(tmp_path):
    writer = RecordingWriter(tmp_path / "run_recording.jsonl")

    def produce(kind):
        for index in range(1000):
            writer.put({"event_type": kind, "index": index, "data": {"invalid": float("nan")}})

    threads = [threading.Thread(target=produce, args=(kind,)) for kind in ("gaze", "diagnostic", "response")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    writer.close()
    rows = list(read_records(writer.path))
    assert len(rows) == 3001
    for kind in ("gaze", "diagnostic", "response"):
        assert [row["index"] for row in rows if row["event_type"] == kind] == list(range(1000))
    assert all(row["data"]["invalid"] is None for row in rows if "data" in row)
    assert "NaN" not in writer.path.read_text()


def test_queue_overflow_is_an_explicit_error_instead_of_dropped_samples(monkeypatch, tmp_path):
    entered, release = threading.Event(), threading.Event()
    original_sync = RecordingWriter._sync

    def blocked_sync(writer):
        entered.set()
        release.wait(2)
        original_sync(writer)

    monkeypatch.setattr(RecordingWriter, "_sync", blocked_sync)
    writer = RecordingWriter(tmp_path / "run_recording.jsonl", sync_interval=0.005, max_records=1)
    writer.put({"event_type": "gaze", "index": 0})
    assert entered.wait(1)
    try:
        writer.put({"event_type": "gaze", "index": 1})
        with pytest.raises(PrimaryLogError, match="queue is full"):
            writer.put({"event_type": "gaze", "index": 2})
    finally:
        release.set()
        with pytest.raises(PrimaryLogError):
            writer.close()
    assert [row["index"] for row in read_records(writer.path) if row["event_type"] == "gaze"] == [0, 1]


def test_corrupt_final_complete_line_is_reported(tmp_path):
    path = tmp_path / "run_recording.jsonl"
    path.write_text(json.dumps({"event_type": "valid"}) + "\ninvalid\n")
    with pytest.raises(json.JSONDecodeError):
        list(read_records(path))


def test_durability_deadline_reports_a_stalled_writer(monkeypatch, tmp_path):
    entered, release = threading.Event(), threading.Event()
    original_sync = RecordingWriter._sync

    def blocked_sync(writer):
        entered.set()
        release.wait(2)
        original_sync(writer)

    monkeypatch.setattr(RecordingWriter, "_sync", blocked_sync)
    writer = RecordingWriter(tmp_path / "run_recording.jsonl", sync_interval=0.005,
                             max_unsaved_seconds=0.05)
    writer.put({"event_type": "response", "response": 3})
    assert entered.wait(1)
    try:
        time.sleep(0.06)
        with pytest.raises(PrimaryLogError, match="stalled"):
            writer.check_health()
    finally:
        release.set()
        with pytest.raises(PrimaryLogError):
            writer.close()


def test_writer_can_resume_after_an_idle_interval_without_false_stall(tmp_path):
    writer = RecordingWriter(tmp_path / "run_recording.jsonl", sync_interval=0.005,
                             max_unsaved_seconds=0.05)
    time.sleep(0.06)
    writer.put({"event_type": "response", "response": 3})
    writer.checkpoint()
    time.sleep(0.06)
    writer.put({"event_type": "response", "response": 4})
    writer.close()
    assert writer.accepted == writer.durable == 3  # Two responses and the count summary.


def test_slow_progress_cannot_hide_an_old_unsaved_backlog(monkeypatch, tmp_path):
    import recording_storage
    original_dumps = recording_storage.json.dumps

    def slow_encode(*args, **kwargs):
        time.sleep(0.035)
        return original_dumps(*args, **kwargs)

    monkeypatch.setattr(recording_storage.json, "dumps", slow_encode)
    writer = RecordingWriter(tmp_path / "run_recording.jsonl", sync_interval=0.005,
                             max_unsaved_seconds=0.08)
    for index in range(10):
        writer.put({"event_type": "gaze", "index": index})
    try:
        time.sleep(0.12)
        assert 0 < writer.durable < 10
        with pytest.raises(PrimaryLogError, match="stalled"):
            writer.check_health()
    finally:
        with pytest.raises(PrimaryLogError):
            writer.close()
