import json
from pathlib import Path

from openpyxl import load_workbook
import pytest
import recording_storage

import task_storage
from task_storage import PrimaryLogError, SessionStore, recover_workbook


def records():
    return [
        {"event_type": "session_snapshot", "session": {"session_id": "run", "status": "running"}},
        {"event_type": "trial_snapshot", "trial": {
            "trial_uid": "run_1", "trial_status": "running", "section": "Section1",
            "image_id": "image.jpg", "image_onset_perf_ns": 100,
        }},
        {"event_type": "rows_snapshot", "rows": [{
            "trial_uid": "run_1", "question_page": 1, "item_id": 1,
            "response": 2, "response_status": "unconfirmed", "revision_count": 0,
        }]},
        {"event_type": "rows_snapshot", "rows": [{
            "trial_uid": "run_1", "question_page": 1, "item_id": 1,
            "response": 5, "response_status": "unconfirmed", "revision_count": 1,
        }]},
    ]


def data_rows(path):
    workbook = load_workbook(path, read_only=True)
    try:
        values = iter(workbook["Experiment Data"].values)
        header = next(values)
        return [dict(zip(header, row)) for row in values]
    finally:
        workbook.close()


def test_recovery_keeps_latest_unconfirmed_selection_and_handles_truncated_tail(tmp_path):
    journal, workbook = tmp_path / "run_task_events.jsonl", tmp_path / "run.xlsx"
    store = SessionStore(journal, workbook)
    store.append_batch(records())
    store.close()
    with journal.open("a", encoding="utf-8") as handle:
        handle.write('{"unfinished":')
    recovered = recover_workbook(journal)
    rows = data_rows(recovered)
    assert len(rows) == 1
    assert rows[0]["response"] == 5
    assert rows[0]["revision_count"] == 1
    assert rows[0]["response_status"] == "unconfirmed"
    assert rows[0]["trial_status"] == "interrupted"
    assert rows[0]["session_status"] == "interrupted"


def test_locked_workbook_uses_recording_for_recovery_without_extra_files(monkeypatch, tmp_path):
    journal, workbook = tmp_path / "run_task_events.jsonl", tmp_path / "run.xlsx"
    store = SessionStore(journal, workbook)
    store.append_batch(records())
    store.close()
    workbook.write_bytes(b"previous workbook")
    original_open = Path.open

    def locked_destination(path, mode="r", *args, **kwargs):
        if path == workbook and "w" in mode:
            raise PermissionError("Workbook is open in Excel")
        return original_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", locked_destination)
        assert not store.export()
        assert workbook.read_bytes() == b"previous workbook"
        assert store.recovery_path is None
        assert set(tmp_path.iterdir()) == {journal, workbook}
    assert recover_workbook(journal) == workbook
    assert data_rows(workbook)[0]["response"] == 5


def test_interrupted_excel_write_is_rebuilt_from_recording_to_same_filename(monkeypatch, tmp_path):
    journal, workbook = tmp_path / "run_task_events.jsonl", tmp_path / "run.xlsx"
    store = SessionStore(journal, workbook)
    store.append_batch(records())
    store.close()
    original_recording = journal.read_bytes()

    def broken_save(target, *args, **kwargs):
        Path(target).write_bytes(b"incomplete zip")
        raise OSError("Injected disk write failure")

    with monkeypatch.context() as patch:
        patch.setattr(task_storage, "write_xlsx", broken_save)
        assert not store.export()
        assert journal.read_bytes() == original_recording
        assert not list(tmp_path.glob("*.tmp.xlsx"))
    assert data_rows(recover_workbook(journal))[0]["response"] == 5
    assert set(tmp_path.iterdir()) == {journal, workbook}


def test_primary_log_failure_stops_instead_of_claiming_success(monkeypatch, tmp_path):
    store = SessionStore(tmp_path / "events.jsonl", tmp_path / "run.xlsx")

    def failed_fsync(fd):
        raise OSError("Injected disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(recording_storage.os, "fsync", failed_fsync)
        store.append_batch(records())
        with pytest.raises(PrimaryLogError):
            store.recording.checkpoint()
    with pytest.raises(PrimaryLogError, match="must stop"):
        store.append_batch(records())
    assert store.primary_failed
    with pytest.raises(PrimaryLogError):
        store.close()


def test_excel_export_is_forbidden_while_acquisition_is_active(tmp_path):
    store = SessionStore(tmp_path / "run_recording.jsonl", tmp_path / "run_task.xlsx")
    try:
        with pytest.raises(RuntimeError, match="after acquisition stops"):
            store.export()
        assert not list(tmp_path.glob("*.xlsx"))
    finally:
        store.close()


def test_snapshots_store_only_changes_and_recover_identically(tmp_path):
    journal = tmp_path / "run_recording.jsonl"
    store = SessionStore(journal, tmp_path / "run_task.xlsx")
    original = records()
    store.append_batch(original)
    store.append_batch([original[-1]])
    store.close()
    saved = list(recording_storage.read_records(journal))
    assert len(saved) == 5
    assert saved[-1]["event_type"] == "recording_summary"
    assert saved[-2]["rows"][0] == {"trial_uid": "run_1", "question_page": 1, "item_id": 1,
                                    "response": 5, "revision_count": 1}
    assert data_rows(recover_workbook(journal))[0]["response"] == 5


def test_corrupt_record_in_middle_is_not_silently_ignored(tmp_path):
    journal = tmp_path / "events.jsonl"
    journal.write_text(json.dumps(records()[0]) + "\ninvalid\n" + json.dumps(records()[1]), encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        recover_workbook(journal)
