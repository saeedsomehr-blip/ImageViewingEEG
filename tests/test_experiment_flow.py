"""Run the real task and response handling without opening windows or devices."""

import csv
import json
import os
from pathlib import Path
import random
import sys
import time as real_time
import task_storage
import recording_storage
import shutil
import threading
from types import ModuleType, SimpleNamespace

from PIL import Image
from openpyxl import load_workbook
import pytest


ROOT = Path(__file__).resolve().parents[1]


def copy_local_stimuli(tmp_path, missing_section3_image):
    for folder in ("S01", "S02", "S03"):
        destination = tmp_path / folder
        destination.mkdir()
        for source in (ROOT / folder).iterdir():
            if missing_section3_image and folder == "S03" and source.stem == "10":
                continue
            try:
                os.link(source, destination / source.name)
            except OSError:
                shutil.copyfile(source, destination / source.name)


def run_simulated_task(monkeypatch, tmp_path, *, connected=True, seed=17,
                       abort_on_second_page=False, missing_section3_image=False,
                       abort_after_section3_images=None, abort_after_selections=None,
                       io_delay_s=0, post_ok=True, with_eye=False, initialization_error=False):
    # In a public checkout, exercise the same file layout with blank test inputs.
    if not any((ROOT / name).exists() for name in ("S01", "S02", "S03")):
        with (ROOT / "analysis/aoi_image_crosswalk.csv").open(encoding="utf-8-sig") as stream:
            for row in csv.DictReader(stream):
                path = tmp_path / row["task_image"]
                if path.exists() or (missing_section3_image and path.parent.name == "S03" and path.stem == "10"):
                    continue
                path.parent.mkdir(exist_ok=True)
                Image.new("RGB", (int(row["width"]), int(row["height"]))).save(path)
    else:
        copy_local_stimuli(tmp_path, missing_section3_image)


    state = SimpleNamespace(
        now=0.0, markers=[], presentations=[], minimized=[], pages=0,
        cleanups=[], callbacks=[], fixation_waits=[], image_times=[], image_creations=[],
        active_mouse=None, confirmations=[], revisions=[], io_times=[], finalizer=None,
        early_next_clicks=[], question_space_polls=0, button_draws=[],
        gaze_samples=0,
    )

    class Clock:
        def __init__(self):
            self.reset()

        def reset(self):
            self.start = state.now

        def getTime(self):
            return state.now - self.start

    class Window:
        def __init__(self, **kwargs):
            self.size = kwargs["size"]
            self.fullscreen = kwargs["fullscr"]
            self.winHandle = SimpleNamespace(_hwnd=1)
            self.pending = []
            self.drawn_image = None
            self.displayed_image = None
            self.drawn_fixation = False
            self.displayed_fixation = False
            self.closed = False
            state.window = self

        def callOnFlip(self, callback, *args, **kwargs):
            self.pending.append((callback, args, kwargs))

        def timeOnFlip(self, target, field):
            self.callOnFlip(lambda: target.update({field: state.now}))

        def getActualFrameRate(self):
            return 60.0

        def flip(self):
            state.now += 1 / 60
            self.displayed_image = self.drawn_image
            self.displayed_fixation = self.drawn_fixation
            if self.drawn_image:
                state.presentations.append(self.drawn_image)
                state.image_times.append(state.now)
                assert len(state.image_creations) == 29
                assert hasattr(state, "prepared_questions")
            self.drawn_image = None
            self.drawn_fixation = False
            callbacks, self.pending = self.pending, []
            for callback, args, kwargs in callbacks:
                callback(*args, **kwargs)
            if with_eye and hasattr(state, "recording_store"):
                state.gaze_samples += 1
                state.recording_store.recording.put({
                    "event_type": "gaze", "source": "tobii", "sample_index": state.gaze_samples,
                    "host_arrival_perf_ns": int(state.now * 1e9),
                    "data": {"system_time_stamp": 1000000 + int(state.now * 1e6),
                             "device_time_stamp": int(state.now * 1e6),
                             "left_gaze_point_on_display_area": [0.5, 0.5],
                             "left_gaze_point_validity": True},
                })
            return state.now

        def close(self):
            self.closed = True

    class Stimulus:
        def __init__(self, win, **kwargs):
            self.win = win
            self.__dict__.update(kwargs)
            if kwargs.get("pos") == (300, 180):
                state.prepared_questions = True
            if "width" in kwargs and "height" in kwargs:
                state.next_button_position = kwargs["pos"]

        def draw(self):
            if getattr(self, "text", None) == "+":
                self.win.drawn_fixation = True
            if hasattr(self, "width") and state.active_mouse is not None:
                state.button_draws.append((state.pages, self.fillColor))

    class ImageStimulus(Stimulus):
        def __init__(self, win, **kwargs):
            super().__init__(win, **kwargs)
            if "image" in kwargs:
                assert not state.presentations
                state.image_creations.append(kwargs["image"])

        def draw(self):
            assert Path(self.image).is_file()
            self.win.drawn_image = self.image

    class Mouse:
        def __init__(self, **kwargs):
            self.calls = 0
            self.clicks = 0
            self.actions = 0
            if kwargs.get("visible"):
                state.active_mouse = self
            else:
                state.active_mouse = None

        def clickReset(self):
            state.pages += 1
            self.item_count = 3 if state.pages % 2 else 6
            state.prepared_questions = True
            if abort_on_second_page and state.pages == 2:
                raise SystemExit()

        def getPressed(self):
            self.calls += 1
            return (self.calls % 2 == 0, False, False)

        def getPos(self):
            if self.actions == 0:
                state.early_next_clicks.append(state.pages)
                position = state.next_button_position
            elif self.actions <= self.item_count:
                item = self.actions - 1
                rating = (item % 5) + 1
                position = (-580 + (rating - 1) * 100, 180 - item * 100)
                self.clicks += 1
            elif self.actions == self.item_count + 1:
                position = (-180, 180)  # Revise the first answer before continuing.
                self.clicks += 1
            else:
                state.confirmations.append(state.pages)
                position = state.next_button_position
            self.actions += 1
            return position

    def quit_task():
        raise SystemExit()

    def wait(seconds):
        if state.window.displayed_fixation:
            state.fixation_waits.append((len(state.presentations), seconds))
        state.now += max(seconds, 0.05)

    def get_keys(keyList=None):
        if keyList == ["q"]:
            section3_count = sum(Path(path).parent.name == "S03" for path in state.presentations)
            if abort_after_section3_images is not None and section3_count >= abort_after_section3_images:
                return ["q"]
            if abort_after_selections is not None and state.active_mouse is not None and state.active_mouse.clicks >= abort_after_selections:
                return ["q"]
            return []
        if keyList == ["space"]:
            if state.active_mouse is not None:
                state.question_space_polls += 1
            return ["space"]  # Space must not confirm even a fully answered page.
        return ["space"]

    def participant_dialog(info, **kwargs):
        info["Participant ID"] = "test_participant"
        return SimpleNamespace(OK=True)

    def send_marker_on_flip(win, code, label, trial, picture, **kwargs):
        if connected:
            def send():
                # This must run on the image's display flip.
                assert Path(win.displayed_image).name == picture
                state.markers.append((label, trial, picture, code - 0x60))
            win.callOnFlip(send)
        return connected

    def get_trigger_result(label, trial, picture):
        if not connected:
            return None
        return dict(postmessage_ok=post_ok, postmessage_error_down=0 if post_ok else 5,
                    postmessage_error_char=0 if post_ok else 5, postmessage_error_up=0 if post_ok else 5,
                    postmessage_duration_ms=0.1, postmessage_begin_perf_ns=int(state.now * 1e9),
                    postmessage_end_perf_ns=int(state.now * 1e9) + 100000)

    def register_finalizer(callback):
        state.finalizer = callback

    def initialize_devices(*args, store, **kwargs):
        state.recording_store = store
        if initialization_error:
            raise RuntimeError("Simulated device initialization failure")

    def metadata():
        values = {"brainvision_connected": connected}
        if with_eye:
            values.update(recording_start_system_us=1000000,
                          recording_start_wall_iso="2026-11-03T10:00:00+03:30",
                          recording_stop_system_us=1000000 + int(state.now * 1e6),
                          tracker={"gaze_output_frequency_hz": 250.0})
        return values

    fake_time = ModuleType("time")
    fake_time.__dict__.update(vars(real_time))
    fake_time.time = lambda: 1800000000 + state.now
    fake_time.time_ns = lambda: 1800000000000000000 + int(state.now * 1e9)
    fake_time.perf_counter_ns = lambda: int(state.now * 1e9)
    original_sync = recording_storage.RecordingWriter._sync
    def delayed_sync(writer):
        assert threading.current_thread() is not threading.main_thread()
        state.io_times.append(state.now)
        if io_delay_s:
            real_time.sleep(io_delay_s)
        return original_sync(writer)
    monkeypatch.setattr(recording_storage.RecordingWriter, "_sync", delayed_sync)
    original_export = task_storage.SessionStore.export
    def checked_export(store):
        assert state.window.closed, "Excel work must occur after presentation ends"
        assert not hasattr(store, "recording") or store.recording.closed
        return original_export(store)
    monkeypatch.setattr(task_storage.SessionStore, "export", checked_export)

    modules = {
        "psychopy": {
            "visual": SimpleNamespace(Window=Window, TextStim=Stimulus,
                                      ImageStim=ImageStimulus, Circle=Stimulus, Rect=Stimulus),
            "core": SimpleNamespace(Clock=Clock, wait=wait, quit=quit_task),
            "event": SimpleNamespace(
                Mouse=Mouse, clearEvents=lambda **kwargs: None,
                getKeys=get_keys, waitKeys=lambda **kwargs: ["escape"],
            ),
            "gui": SimpleNamespace(DlgFromDict=participant_dialog),
        },
        "main_task_part1": {
            "initialize_devices": initialize_devices,
            "select_tobii_before_window": lambda: object() if with_eye else None,
            "send_marker_on_flip": send_marker_on_flip,
            "attachFlipReturn": lambda *args: None,
            "get_trigger_result": get_trigger_result,
            "register_session_finalizer": register_finalizer,
            "get_device_metadata": metadata,
            "stop_devices": lambda: state.cleanups.append(True),
            "tobii_system_time_us": lambda: 1000000 + int(state.now * 1e6) if with_eye else None,
        },
        "ctypes": {
            "windll": SimpleNamespace(user32=SimpleNamespace(
                GetSystemMetrics=lambda index: (1920, 1080)[index],
                ShowWindow=lambda *args: state.minimized.append(args),
                IsIconic=lambda hwnd: False,
            )),
        },
        "arabic_reshaper": {"reshape": lambda text: text},
        "bidi": {},
        "bidi.algorithm": {"get_display": lambda text: text},
        "atexit": {"register": lambda callback: state.callbacks.append(callback)},
    }
    for name, attributes in modules.items():
        module = ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setitem(sys.modules, "time", fake_time)
    monkeypatch.setattr(random, "shuffle", random.Random(seed).shuffle)

    namespace = {"__file__": str(tmp_path / "main_task_part2.py")}
    source = (ROOT / "main_task_part2.py").read_text(encoding="utf-8")
    try:
        exec(compile(source, str(ROOT / "main_task_part2.py"), "exec"), namespace)
    except SystemExit:
        if state.finalizer:
            state.finalizer("aborted", "Simulated interruption")
    except Exception as exc:
        if state.finalizer:
            state.finalizer("failed", str(exc))
        raise
    finally:
        for callback in reversed(state.callbacks):
            callback()
    return namespace, state


def workbook_rows(path):
    workbook = load_workbook(path, read_only=True)
    try:
        rows = iter(workbook.active.values)
        headers = next(rows)
        return headers, [{key: int(value) if key.endswith(("_ns", "_us")) and isinstance(value, str) else value
                          for key, value in zip(headers, row)} for row in rows]
    finally:
        workbook.close()


@pytest.mark.parametrize("connected,seed", [(True, 17), (True, 51), (False, 17)])
def test_complete_experiment(monkeypatch, tmp_path, connected, seed):
    task, state = run_simulated_task(monkeypatch, tmp_path, connected=connected, seed=seed,
                                     io_delay_s=0.05 if not connected else 0)
    files = task["section_excel_files"]
    assert files["Section1"] == files["Section2"] == files["Section3"]
    assert Path(files["Section3"]).name == task["SESSION_ID"] + "_task.xlsx"
    assert len(list((tmp_path / "data").glob("*.xlsx"))) == 1

    headers, all_rows = workbook_rows(files["Section1"])
    shared = [row for row in all_rows if row["section"] != "Section3"]
    third = [row for row in all_rows if row["section"] == "Section3"]
    assert len(shared) == 171
    assert len(third) == 10
    assert len(all_rows) == 181
    assert {row["section"] for row in shared} == {"Section1", "Section2"}
    assert {row["section"] for row in third} == {"Section3"}

    events = [json.loads(line) for line in Path(task["task_event_file"]).read_text("utf-8").splitlines()]
    manifest = next(event["manifest"] for event in events if event["event_type"] == "task_manifest")
    assert {path.name for path in (tmp_path / "data").iterdir()} == {
        task["SESSION_ID"] + "_task.xlsx", task["SESSION_ID"] + "_recording.jsonl"}
    onsets = [event for event in events if event["event_type"] == "image_onset"]
    responses = [event for event in events if event["event_type"] == "response"]
    assert len(onsets) == 29
    assert len(responses) == 171
    assert state.pages == 38
    assert not any(event.get("section") == "Section3" and event["event_type"] in
                   ("question_onset", "response") for event in events)
    assert [event["image_order"] for event in onsets] == list(range(1, 30))
    assert [Path(path).name for path in state.presentations] == [event["image_id"] for event in onsets]
    assert state.minimized == []
    assert state.window.closed and state.cleanups
    fixation_starts = [event for event in events if event["event_type"] == "fixation_onset"]
    assert [event["duration_s"] for event in fixation_starts].count(5) == 10
    assert [event["duration_s"] for event in fixation_starts].count(2) == 20
    assert len([event for event in events if event["event_type"] == "fixation_offset"]) == 30
    assert len([event for event in events if event["event_type"] == "page_confirmed"]) == 38
    assert len([event for event in events if event["event_type"] == "response_revision"]) == 38
    assert len(state.confirmations) == 38
    assert len(state.early_next_clicks) == 38
    assert state.question_space_polls == 0
    first_draw_per_page = dict(reversed(state.button_draws))
    assert all(color == (-0.7, -0.7, -0.7) for color in first_draw_per_page.values())
    assert all(event["confirmation_method"] == "mouse_next" for event in events
               if event["event_type"] == "page_confirmed")
    assert state.image_times == pytest.approx([event["perf_counter_ns"] / 1e9 for event in onsets])

    for section, count, folder in (("Section1", 10, "S01"), ("Section2", 9, "S02"), ("Section3", 10, "S03")):
        section_rows = [row for row in all_rows if row["section"] == section]
        section_onsets = [event for event in onsets if event["section"] == section]
        prefix = section.lower()
        assert [event["trial_number"] for event in section_onsets] == list(range(1, count + 1))
        assert [event["image_id"] for event in section_onsets] == manifest[prefix + "_order"]
        mapping = manifest[prefix + "_trigger_keys"]
        if section == "Section3":
            assert all(mapping[name] == int(Path(name).stem) - 1 for name in mapping)
        else:
            assert mapping == {name: digit for digit, name in enumerate(sorted(mapping))}
        assert any(event["eeg_trigger_key"] != index for index, event in enumerate(section_onsets))
        for onset in section_onsets:
            rows = [row for row in section_rows if row["image_id"] == onset["image_id"]]
            if section == "Section3":
                assert len(rows) == 1
                assert all(rows[0][field] is None for field in
                           ("question_page", "item_id", "item_text", "response", "reaction_time"))
            else:
                assert len(rows) == 9
                assert {(row["question_page"], row["item_id"]) for row in rows} == {
                    *((1, item) for item in range(1, 4)),
                    *((2, item) for item in range(1, 7)),
                }
                assert all(row["item_text"] for row in rows)
            assert all(row["participant_id"] == "test_participant" for row in rows)
            assert all(row["eeg_trigger_key"] == mapping[row["image_id"]] for row in rows)
            assert all(row["image_order"] == onset["image_order"] for row in rows)
            assert all(row["image_duration"] == 12 for row in rows)
            assert all(row["trial_start"] <= row["image_onset"] <= row["trial_end"] for row in rows)
            assert all(row["timestamp"] for row in rows)
        assert all(Path(path).parent.name == folder for path in state.presentations
                   if Path(path).name in mapping)

    selections = [event for event in events if event["event_type"] in ("response", "response_revision")]
    latest = {(event["trial_uid"], event["question_page"], event["item_id"]): event for event in selections}
    for row in shared:
        response = latest[(row["trial_uid"], row["question_page"], row["item_id"])]
        assert row["response"] == response["response"]
        assert row["reaction_time"] == pytest.approx(response["reaction_time_s"])
        assert row["response_status"] == "confirmed"
        assert row["page_confirmation_perf_ns"] >= row["response_perf_ns"]
        if row["item_id"] == 1:
            assert row["response"] == 5 and row["revision_count"] == 1
            assert row["first_reaction_time_s"] < row["last_reaction_time_s"]
    for row in all_rows:
        assert row["session_status"] == "complete"
        assert row["trial_status"] == "complete"
        assert row["image_duration_actual_s"] >= 12
        assert row["trigger_status"] == ("posted" if connected else "skipped")
        assert row["trigger_attempted"] == connected
        assert row["image_onset"] == pytest.approx(1800000000 + row["image_onset_perf_ns"] / 1e9)
    workbook = load_workbook(files["Section1"], read_only=True)
    assert workbook.sheetnames == ["Experiment Data", "Trials", "Session", "Stimuli", "Triggers"]
    trial_records = list(workbook["Trials"].values)
    assert len(trial_records) == 30
    workbook.close()
    for row in all_rows:
        if row.get("fixation_duration_s") is not None:
            assert row["fixation_duration_actual_s"] >= row["fixation_duration_s"]
            assert row["fixation_duration_actual_s"] < row["fixation_duration_s"] + 0.1
        if row["section"] != "Section3":
            assert row["trial_end_perf_ns"] >= row["page_confirmation_perf_ns"]
    assert len(state.markers) == (29 if connected else 0)
    if connected:
        assert state.markers == [
            (event["section"] + "_image", event["trial_number"], event["image_id"], event["eeg_trigger_key"])
            for event in onsets
        ]
    assert manifest["section_excel_files"] == files
    assert set(manifest["section3_image_geometry"]) == set(task["section3_images"])
    assert manifest["fixation_duration_s"] == 2
    assert manifest["section3_fixation_duration_s"] == 5
    assert manifest["section3_has_questions"] is False


def test_completed_page_survives_interruption(monkeypatch, tmp_path):
    task, state = run_simulated_task(monkeypatch, tmp_path, abort_on_second_page=True)
    _, rows = workbook_rows(task["excel_file"])
    assert len(rows) == 3
    assert {row["question_page"] for row in rows} == {1}
    assert not any(row["section"] == "Section3" for row in rows)


def test_full_task_with_eye_exports_only_three_files_and_every_sample(monkeypatch, tmp_path):
    task, state = run_simulated_task(monkeypatch, tmp_path, with_eye=True)
    assert {path.name for path in (tmp_path / "data").iterdir()} == {
        task["SESSION_ID"] + suffix for suffix in ("_task.xlsx", "_eye.xlsx", "_recording.jsonl")}
    eye = load_workbook(tmp_path / "data" / (task["SESSION_ID"] + "_eye.xlsx"), read_only=True)
    rows = iter(eye["Data"].values)
    header = next(rows)
    records = [dict(zip(header, row)) for row in rows]
    eye.close()
    assert len(records) == state.gaze_samples
    assert {row["MediaName"] for row in records if row["MediaName"]} == {
        Path(image).name for image in state.presentations}
    assert len(workbook_rows(task["excel_file"])[1]) == 181
    worker = task["store"].eye_exporter
    assert worker.result["type"] == "done", worker.result
    assert worker.result["pid"] != os.getpid()
    assert worker.result["rows"] == state.gaze_samples


def test_section3_trials_survive_interruption(monkeypatch, tmp_path):
    task, state = run_simulated_task(monkeypatch, tmp_path, abort_after_section3_images=3)
    _, rows = workbook_rows(task["excel_file"])
    third = [row for row in rows if row["section"] == "Section3"]
    assert len(rows) == 174
    assert len(third) == 3
    assert [row["trial_number"] for row in third] == [1, 2, 3]
    assert [row["image_order"] for row in third] == [20, 21, 22]
    assert state.window.closed and state.cleanups


def test_section3_requires_ten_images(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="Section 3 must contain exactly 10 images; found 9"):
        run_simulated_task(monkeypatch, tmp_path, missing_section3_image=True)


def test_device_initialization_failure_preserves_identity_and_closes_window(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="initialization failure"):
        run_simulated_task(monkeypatch, tmp_path, initialization_error=True)
    outputs = list((tmp_path / "data").iterdir())
    assert len(outputs) == 2
    recording = next(path for path in outputs if path.name.endswith("_recording.jsonl"))
    snapshots = [row["session"] for row in recording_storage.read_records(recording)
                 if row["event_type"] == "session_snapshot"]
    metadata = {}
    for snapshot in snapshots:
        metadata.update(snapshot)
    assert metadata["participant_id"] == "test_participant"
    assert metadata["status"] == "failed"
    assert "initialization failure" in metadata["reason"]


@pytest.mark.parametrize("fullscreen", [False, True])
def test_partial_page_keeps_latest_answer_without_confirmation(monkeypatch, tmp_path, fullscreen):
    monkeypatch.setenv("TEST4_FULLSCREEN", "1" if fullscreen else "0")
    task, state = run_simulated_task(monkeypatch, tmp_path, abort_after_selections=2)
    _, rows = workbook_rows(task["excel_file"])
    assert len(rows) == 2
    assert all(row["response_status"] == "unconfirmed" for row in rows)
    assert all(row["page_confirmation_time"] is None for row in rows)
    assert all(row["trial_status"] == "aborted" for row in rows)
    assert all(row["session_status"] == "aborted" for row in rows)
    recovered = task_storage.recover_workbook(task["task_event_file"])
    assert workbook_rows(recovered)[1] == rows
    assert state.confirmations == []
    assert state.window.fullscreen == fullscreen
    assert task["session_metadata"]["fullscreen"] == fullscreen


def test_disk_delay_does_not_shift_onset_or_remove_response_time(monkeypatch, tmp_path):
    task, state = run_simulated_task(monkeypatch, tmp_path, io_delay_s=0.05, abort_on_second_page=True)
    _, rows = workbook_rows(task["excel_file"])
    events = [json.loads(line) for line in Path(task["task_event_file"]).read_text("utf-8").splitlines()]
    onset = next(event for event in events if event["event_type"] == "image_onset")
    assert onset["perf_counter_ns"] / 1e9 == pytest.approx(state.image_times[0])
    assert all(row["image_onset_perf_ns"] == onset["perf_counter_ns"] for row in rows)
    assert rows[0]["first_reaction_time_s"] == pytest.approx(2 / 60, abs=1e-8)
    assert state.io_times
    assert rows[0]["reaction_time"] == pytest.approx(
        (rows[0]["response_perf_ns"] - rows[0]["question_onset_perf_ns"]) / 1e9)
    assert rows[0]["reaction_time"] > rows[0]["first_reaction_time_s"]


def test_failed_trigger_result_is_exported_without_claiming_delivery(monkeypatch, tmp_path):
    task, state = run_simulated_task(monkeypatch, tmp_path, post_ok=False, abort_after_selections=2)
    _, rows = workbook_rows(task["excel_file"])
    assert all(row["trigger_attempted"] for row in rows)
    assert all(row["trigger_status"] == "post_failed" for row in rows)
    assert all(row["postmessage_ok"] is False for row in rows)
    assert all(row["postmessage_error_down"] == 5 for row in rows)


def test_primary_log_failure_stops_before_any_image(monkeypatch, tmp_path):
    def disk_failure(fd):
        raise OSError("Disk unavailable")
    monkeypatch.setattr(recording_storage.os, "fsync", disk_failure)
    with pytest.raises(task_storage.PrimaryLogError):
        run_simulated_task(monkeypatch, tmp_path)
    assert not list((tmp_path / "data").glob("*_session.json"))
    assert not list((tmp_path / "data").glob("*.xlsx"))
