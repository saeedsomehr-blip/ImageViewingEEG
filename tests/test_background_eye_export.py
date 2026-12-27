"""Exercise the real exporter subprocess and compare it with offline recovery."""

import os
import time

from openpyxl import load_workbook
import pytest

from eye_export import BackgroundEyeExport
from task_storage import SessionStore, export_eye_workbook, eye_export_options
from tobii_recording import export_studio_xlsx


def session(tmp_path):
    store = SessionStore(tmp_path / "run_recording.jsonl", tmp_path / "run_task.xlsx")
    store.append_batch([
        {"event_type": "session_snapshot", "session": {
            "participant_id": "P01-آزمون", "session_id": "run", "status": "running",
            "screen_size_px": [1920, 1080], "journal_schema_version": 3}},
        {"event_type": "device_metadata", "devices": {
            "recording_start_system_us": 1000000, "recording_start_wall_iso": "2026-11-03T10:00:00+03:30",
            "tracker": {"display_area": {"width_mm": 500, "height_mm": 300}}}},
        {"event_type": "task_manifest", "manifest": {
            "section1_image_geometry": {"image.png": {"display_size": [900, 450], "source_size": [200, 100]}}}},
        {"event_type": "trial_snapshot", "trial": {
            "trial_uid": "trial1", "section": "Section1", "image_id": "image.png", "image_order": 1,
            "trial_status": "running", "image_onset_tobii_us": 1000000, "image_onset_perf_ns": 1000000000}},
    ])
    return store


def add_gaze(store, first, count):
    for index in range(first, first + count):
        store.recording.put({"event_type": "gaze", "sample_index": index + 1,
            "host_arrival_perf_ns": 1000000000 + index * 4000000,
            "data": {"system_time_stamp": 1000000 + index * 4000, "device_time_stamp": index * 4000,
                     "left_gaze_point_on_display_area": [0.4, 0.5],
                     "right_gaze_point_on_display_area": [0.6, 0.5],
                     "left_gaze_point_validity": True, "right_gaze_point_validity": True,
                     "left_pupil_diameter": 3.5, "right_pupil_diameter": 3.7}})


def wait_until(condition, timeout=10.0):
    deadline = time.perf_counter() + timeout
    while not condition():
        if time.perf_counter() >= deadline:
            raise AssertionError("Timed out waiting for the background exporter")
        time.sleep(0.02)


def workbook_rows(path):
    book = load_workbook(path, read_only=True)
    try:
        return list(book["Data"].values)
    finally:
        book.close()


def test_eye_rows_are_written_during_acquisition_and_match_offline_export(tmp_path):
    store = session(tmp_path)
    try:
        store.recording.checkpoint()
        store.start_eye_export()
        worker = store.eye_exporter
        assert worker.ready.is_set(), worker.result
        assert worker.process.pid != os.getpid()
        if os.name == "nt":
            import ctypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetPriorityClass.argtypes = [ctypes.c_void_p]
            kernel.GetPriorityClass.restype = ctypes.c_ulong
            assert kernel.GetPriorityClass(int(worker.process._handle)) == 0x4000
        add_gaze(store, 0, 2000)
        store.append_batch([{"event_type": "trial_snapshot", "trial": {
            **store.trials["trial1"], "image_offset_tobii_us": 9000000,
            "image_offset_perf_ns": 9000000000}}])
        store.recording.checkpoint()
        wait_until(lambda: worker.progress.get("rows", 0) >= 1900)
        assert not store.recording.closed
        assert not worker.finished.is_set()
        assert worker.output_path.exists()
        add_gaze(store, 2000, 500)  # Questions after offset must stay unlabelled.
        store.append_batch([
            {"event_type": "device_metadata", "devices": {"recording_stop_system_us": 11000123}},
            {"event_type": "session_snapshot", "session": {"status": "complete"}},
        ])
        store.close()
        assert store.export()
        eye_file = export_eye_workbook(store.journal_path, store)
        assert worker.result["type"] == "done", worker.result
        assert worker.result["rows"] == 2500
        assert worker.result["rows_before_finish"] >= 1900
        live_rows = workbook_rows(eye_file)
        header = live_rows[0]
        assert len(header) == 145
        assert live_rows[1][header.index("ParticipantName")] == "P01-آزمون"
        duration = header.index("RecordingDuration")
        assert all(row[duration] == "10000.123" for row in live_rows[1:])
        assert live_rows[1][header.index("MediaName")] == "image.png"
        assert live_rows[-1][header.index("MediaName")] is None
        comparison = tmp_path / "comparison" / "offline.xlsx"
        export_studio_xlsx(store.journal_path, comparison, **eye_export_options(store),
                          recording_duration=10000.123, trials=list(store.trials.values()), manifest=store.manifest)
        assert workbook_rows(comparison) == live_rows
        assert len(list(tmp_path.glob("*.*"))) == 3
    finally:
        if store.eye_exporter is not None:
            store.eye_exporter.abort()
        if not store.recording.closed:
            store.close()


def test_worker_crash_does_not_affect_recording_and_is_rebuilt_after_stop(tmp_path):
    store = session(tmp_path)
    try:
        store.start_eye_export()
        worker = store.eye_exporter
        worker.process.kill()
        worker.process.wait(timeout=5)
        add_gaze(store, 0, 20)
        store.append_batch([{"event_type": "device_metadata", "devices": {"recording_stop_system_us": 1080000}}])
        store.close()
        original = store.journal_path.read_bytes()
        assert store.export()
        eye_file = export_eye_workbook(store.journal_path, store)
        assert worker.result["type"] == "error"
        assert len(workbook_rows(eye_file)) == 21
        assert store.journal_path.read_bytes() == original
        assert store.recording.counts["gaze"] == 20
        assert {path.name for path in tmp_path.iterdir()} == {
            "run_recording.jsonl", "run_task.xlsx", "run_eye.xlsx"}
    finally:
        if store.eye_exporter is not None:
            store.eye_exporter.abort()
        if not store.recording.closed:
            store.close()


def test_abort_removes_incomplete_workbook_and_stops_child(tmp_path):
    store = session(tmp_path)
    try:
        store.start_eye_export()
        worker = store.eye_exporter
        add_gaze(store, 0, 10)
        worker.abort()
        assert worker.process.poll() is not None
        assert not worker.output_path.exists()
        store.close()
        assert store.recording.counts["gaze"] == 10
    finally:
        if store.eye_exporter is not None:
            store.eye_exporter.abort()
        if not store.recording.closed:
            store.close()


def test_partial_tail_is_not_decoded_or_dropped(tmp_path):
    import json
    source = tmp_path / "raw_recording.jsonl"
    output = tmp_path / "raw_eye.xlsx"
    source.write_bytes(b"")
    options = dict(participant="P01", recording_name="raw", recording_start_system_us=1000000,
                   recording_start_wall_iso="2026-11-03T10:00:00+03:30", screen_size=[1920, 1080], tracker_metadata={})
    worker = BackgroundEyeExport(source, output, options)
    try:
        assert worker.start(), worker.result
        record = {"event_type": "gaze", "sample_index": 1,
                  "data": {"system_time_stamp": 1000000, "left_pupil_diameter": 3.5}}
        line = (json.dumps(record) + "\n").encode()
        with source.open("ab", buffering=0) as handle:
            handle.write(line[:30])
            time.sleep(0.06)
            assert worker.result is None
            handle.write(line[30:])
            handle.write(json.dumps({"event_type": "recording_summary", "storage": {
                "record_counts": {"gaze": 1}, "writer_error": None}}).encode() + b"\n")
        assert worker.finish(1), worker.result
        assert len(workbook_rows(output)) == 2
    finally:
        worker.abort()


def test_missing_primary_summary_is_an_error_not_a_successful_short_export(tmp_path):
    store = session(tmp_path)
    try:
        store.start_eye_export()
        add_gaze(store, 0, 5)
        store.recording.checkpoint()
        assert not store.eye_exporter.finish(5, timeout=5)
        assert "without its final" in store.eye_exporter.result["error"]
        assert not store.eye_exporter.output_path.exists()
        store.close()
    finally:
        if store.eye_exporter is not None:
            store.eye_exporter.abort()
        if not store.recording.closed:
            store.close()


def test_next_image_fixation_update_is_not_a_safe_export_checkpoint():
    from eye_export import LiveRecording
    # A fixation offset can be logged on the next image's onset flip. It
    # must not cause that image's samples to be exported before its offset.
    assert not LiveRecording.checkpoint({"event_type": "trial_snapshot", "trial": {
        "trial_uid": "previous", "fixation_offset_perf_ns": 1234}})
    assert not LiveRecording.checkpoint({"event_type": "rows_snapshot", "rows": [{
        "trial_uid": "section3", "question_page": None, "item_id": None}]})
    assert LiveRecording.checkpoint({"event_type": "trial_snapshot", "trial": {
        "trial_uid": "current", "image_offset_perf_ns": 5678}})


def test_export_waits_for_offset_and_preserves_late_samples_and_trial_labels(tmp_path):
    store = session(tmp_path)
    try:
        store.start_eye_export()
        worker = store.eye_exporter
        add_gaze(store, 0, 300)
        store.recording.checkpoint()
        time.sleep(0.1)
        assert worker.progress["rows"] == 0
        assert not worker.finished.is_set()
        store.append_batch([{"event_type": "trial_snapshot", "trial": {
            **store.trials["trial1"], "image_offset_tobii_us": 2200000, "trial_status": "complete"}}])
        store.recording.checkpoint()
        wait_until(lambda: worker.progress["rows"] >= 300)
        store.append_batch([{"event_type": "trial_snapshot", "trial": {
            "trial_uid": "trial2", "section": "Section1", "image_id": "next.png", "image_order": 2,
            "trial_status": "running", "image_onset_tobii_us": 2400000}}])
        # A late-arriving packet still belongs to image 1 by its SDK time.
        add_gaze(store, 290, 1)
        add_gaze(store, 350, 100)
        store.append_batch([
            {"event_type": "trial_snapshot", "trial": {
                **store.trials["trial2"], "image_offset_tobii_us": 2800000, "trial_status": "complete"}},
            {"event_type": "device_metadata", "devices": {"recording_stop_system_us": 2800000}},
        ])
        store.close()
        eye_file = export_eye_workbook(store.journal_path, store)
        rows = workbook_rows(eye_file)
        media = rows[0].index("MediaName")
        assert len(rows) == 402
        assert rows[301][media] == "image.png"
        assert all(row[media] == "next.png" for row in rows[302:])
        assert worker.result["type"] == "done"
    finally:
        if store.eye_exporter is not None:
            store.eye_exporter.abort()
        if not store.recording.closed:
            store.close()


def test_process_start_failure_has_no_finish_timeout_and_preserves_recording(monkeypatch, tmp_path):
    import eye_export
    store = session(tmp_path)
    try:
        def denied(*args, **kwargs):
            raise OSError("Process launch denied")

        monkeypatch.setattr(eye_export.subprocess, "Popen", denied)
        store.start_eye_export()
        assert store.eye_exporter.finished.is_set()
        add_gaze(store, 0, 10)
        store.close()
        eye_file = export_eye_workbook(store.journal_path, store)
        assert store.eye_exporter.result["finish_wait_s"] < 0.5
        assert len(workbook_rows(eye_file)) == 11
        assert store.recording.counts["gaze"] == 10
    finally:
        if not store.recording.closed:
            store.close()


def test_primary_recording_failure_cancels_the_derived_export(tmp_path):
    from recording_storage import PrimaryLogError
    store = session(tmp_path)
    try:
        store.start_eye_export()
        add_gaze(store, 0, 10)
        store.recording.error = "Injected primary recording failure"
        with pytest.raises(PrimaryLogError):
            store.close()
        assert store.eye_exporter.process.poll() is not None
        assert not store.eye_exporter.output_path.exists()
    finally:
        if store.eye_exporter is not None:
            store.eye_exporter.abort()
        if not store.recording.closed:
            with pytest.raises(PrimaryLogError):
                store.close()


def test_parent_pipe_eof_cancels_child_without_an_orphan(tmp_path):
    store = session(tmp_path)
    try:
        store.start_eye_export()
        worker = store.eye_exporter
        worker._close_input()
        assert worker.finished.wait(5)
        assert worker.process.poll() is not None
        assert worker.result["type"] == "error"
        assert not worker.output_path.exists()
        # The raw recorder remains independently usable.
        add_gaze(store, 0, 10)
        store.close()
        assert store.recording.counts["gaze"] == 10
    finally:
        if store.eye_exporter is not None:
            store.eye_exporter.abort()
        if not store.recording.closed:
            store.close()
