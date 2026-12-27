"""Verify the real recorder/export path with SDK callbacks, without hardware."""

import ast
import atexit
import importlib.util
from pathlib import Path
from types import SimpleNamespace

from openpyxl import load_workbook

from recording_storage import read_records
from task_storage import SessionStore, export_eye_workbook, recover_workbook
import tobii_recording
import tobii_tracker
import xlsx_output


ROOT = Path(__file__).resolve().parents[1]


def calibration_saver():
    tree = ast.parse((ROOT / "tobii_calibration.py").read_text(encoding="utf-8"))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in ("save_result", "calibration_eye_samples")]
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                              *functions], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {}
    exec(compile(module, "calibration-save-test", "exec"), namespace)
    return namespace["save_result"]


def gaze(index, stamp):
    return {"source": "tobii", "sample_index": index, "host_arrival_perf_ns": index * 4000000,
            "data": {"system_time_stamp": stamp, "device_time_stamp": stamp - 100,
                     "left_gaze_point_on_display_area": [0.25, 0.5],
                     "right_gaze_point_on_display_area": [0.75, 0.5],
                     "left_gaze_point_validity": True, "right_gaze_point_validity": False,
                     "left_gaze_origin_in_user_coordinate_system": [1, 2, 600],
                     "right_gaze_origin_in_user_coordinate_system": [3, 4, 610],
                     "left_pupil_diameter": 3.5, "right_pupil_diameter": 4.0,
                     "left_pupil_validity": True, "right_pupil_validity": False}}


def test_real_device_integration_has_exactly_three_outputs_and_preserves_studio_schema(monkeypatch, tmp_path):
    monkeypatch.setattr(atexit, "register", lambda callback: None)
    spec = importlib.util.spec_from_file_location("test_device_integration", ROOT / "main_task_part1.py")
    devices = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(devices)
    monkeypatch.setattr(devices, "connect_brainvision", lambda: True)
    callbacks = {}
    sdk = SimpleNamespace(EYETRACKER_GAZE_DATA="gaze", EYETRACKER_TIME_SYNCHRONIZATION_DATA="sync",
                          get_system_time_stamp=lambda: 1000000)
    tracker = SimpleNamespace(subscribe_to=lambda event, callback, **kwargs: callbacks.update({event: callback}),
                              unsubscribe_from=lambda event, callback: callbacks.pop(event, None),
                              get_gaze_output_frequency=lambda: 250.0)
    monkeypatch.setattr(tobii_tracker, "load_tobii_research", lambda: sdk)
    monkeypatch.setattr(tobii_tracker, "tobii_sdk_version", lambda value: "1.11.0")
    monkeypatch.setattr(tobii_tracker, "get_tracker_metadata", lambda *args: {
        "gaze_output_frequency_hz": 250.0, "display_area": {"width_mm": 500, "height_mm": 300}})
    monkeypatch.setattr(tobii_tracker.TobiiTracker, "precheck", lambda self: {"passed": True, "samples": 100})
    save_calibration = calibration_saver()
    sample = SimpleNamespace(position_on_display_area=(0.3, 0.4), validity="used")
    calibration = SimpleNamespace(status="success", calibration_points=[SimpleNamespace(
        position_on_display_area=(0.3, 0.4), left_eye=(sample,), right_eye=())])

    def calibrate(tracker, participant, folder, window=None, recording_sink=None):
        path = save_calibration(participant, calibration, folder, recording_sink=recording_sink)
        return SimpleNamespace(accepted=True, result_path=path)

    monkeypatch.setattr(devices, "load_module", lambda *args: SimpleNamespace(calibrate_tobii=calibrate))
    log = tmp_path / "run_recording.jsonl"
    store = SessionStore(log, tmp_path / "run_task.xlsx")
    try:
        devices.initialize_devices("P01", None, tmp_path, tracker, session_id="run", store=store)
        store.append_batch([
            {"event_type": "session_snapshot", "session": {"participant_id": "P01", "session_id": "run",
             "status": "complete", "screen_size_px": [1920, 1080]}},
            {"event_type": "task_manifest", "manifest": {"section1_order": ["image.png"],
             "section1_trigger_keys": {"image.png": 0}, "section1_image_geometry": {
                 "image.png": {"source_size": [200, 100], "display_size": [900, 450], "position": [0, 0]}}}},
            {"event_type": "trial_snapshot", "trial": {"trial_uid": "trial1", "section": "Section1",
             "image_id": "image.png", "image_order": 1, "trial_status": "complete",
             "image_onset_tobii_us": 1004000, "image_offset_tobii_us": 1008000}},
        ])
        for index, stamp in enumerate((1000000, 1004000, 1008000), 1):
            callbacks["gaze"](gaze(index, stamp)["data"])
        callbacks["sync"]({"device_time_stamp": 50, "system_request_time_stamp": 1000,
                           "system_response_time_stamp": 1002})
        devices.stop_devices()
    finally:
        devices.stop_devices()
        store.close()
    assert store.export()
    eye_file = export_eye_workbook(log, store)
    assert {path.name for path in tmp_path.iterdir()} == {"run_task.xlsx", "run_eye.xlsx", "run_recording.jsonl"}
    saved = list(read_records(log))
    assert len([row for row in saved if row["event_type"] == "gaze"]) == 3
    diagnostic = next(row for row in saved if row["event_type"] == "diagnostic")
    assert diagnostic["kind"] == "time_sync"
    assert diagnostic["data"]["system_response_time_stamp"] == 1002
    result = next(row for row in saved if row["event_type"] == "calibration")
    assert result["points"][0]["left_eye"] == [{"position": [0.3, 0.4], "validity": "used"}]
    workbook = load_workbook(eye_file, read_only=True)
    rows = list(workbook["Data"].values)
    workbook.close()
    assert list(rows[0]) == tobii_recording.STUDIO_FIELDS
    assert len(rows[0]) == 145
    assert rows[0].count("AOI[shoe]Hit") == 15
    records = [dict(zip(rows[0], row)) for row in rows[1:]]
    assert len(records) == 3
    assert records[0]["MediaName"] is None
    assert records[1]["MediaName"] == "image.png"
    assert records[1]["SegmentName"] == "Section1"
    assert records[1]["MediaPosX (ADCSpx)"] == 510
    assert records[1]["GazePointX (ADCSpx)"] == 480
    assert records[1]["PupilLeft"] == 3.5
    assert records[1]["ValidityLeft"] is None  # SDK booleans are not Studio's 0..4 class.
    assert records[1]["FixationIndex"] is None
    assert records[2]["MediaName"] is None  # Offset is exclusive: do not tag question time.
    before = log.read_bytes()
    assert recover_workbook(log) == tmp_path / "run_task.xlsx"
    assert log.read_bytes() == before
    assert len(list(tmp_path.iterdir())) == 3


def test_streamed_xlsx_rollover_preserves_duplicate_headers_and_exact_clocks(monkeypatch, tmp_path):
    monkeypatch.setattr(xlsx_output, "ROW_LIMIT", 3)
    path = tmp_path / "eye.xlsx"
    stamp = 1800000000123456789
    counts = xlsx_output.write_xlsx(path, [("Data", iter([
        ["AOI[shoe]Hit", "AOI[shoe]Hit", "clock_ns"],
        [0, 1, stamp], [True, None, stamp + 1], ["=literal", "Persian: آزمایش", stamp + 2],
    ]))])
    assert counts == {"Data": 2, "Data 2": 1}
    workbook = load_workbook(path, read_only=True)
    first, second = list(workbook["Data"].values), list(workbook["Data 2"].values)
    workbook.close()
    assert first[0] == second[0] == ("AOI[shoe]Hit", "AOI[shoe]Hit", "clock_ns")
    assert first[1] == (0, 1, str(stamp))
    assert second[1] == ("=literal", "Persian: آزمایش", str(stamp + 2))
    assert list(tmp_path.iterdir()) == [path]
