from __future__ import annotations

import importlib.metadata
import statistics
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any


def load_tobii_research():
    try:
        import tobii_research as tr
    except ImportError as exc:
        raise RuntimeError(
            'tobii_research is not installed in this PsychoPy/Python environment. '
            'Use the same legacy Tobii Pro SDK environment that already runs the TX300 calibration script.'
        ) from exc
    return tr


def tobii_sdk_version(tr) -> str:
    for attr in ('__version__', 'version'):
        value = getattr(tr, attr, None)
        if value:
            return str(value)
    for package in ('tobii-research', 'tobii_research'):
        try:
            return importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            pass
    return 'unknown'


def assert_tx300_compatible_sdk(version: str) -> None:
    if version == 'unknown':
        return
    try:
        major = int(version.split('.', 1)[0])
    except (ValueError, TypeError):
        return
    if major >= 2:
        raise RuntimeError(
            f'Installed Tobii Pro SDK appears to be {version}. TX300 is not compatible with Pro SDK 2.0+. '
            'Run this task in the older SDK environment that already works with the calibration script.'
        )


def find_trackers(tr):
    return list(tr.find_all_eyetrackers())


def tracker_label(tracker) -> str:
    return f"{getattr(tracker, 'model', '?')} | S/N {getattr(tracker, 'serial_number', '?')} | {getattr(tracker, 'address', '?')}"


def _point3(value: Any) -> list[float] | None:
    if value is None:
        return None
    try:
        return [float(value[0]), float(value[1]), float(value[2])]
    except Exception:
        try:
            return [float(value.x), float(value.y), float(value.z)]
        except Exception:
            return None


def _distance(a: list[float] | None, b: list[float] | None) -> float | None:
    if a is None or b is None:
        return None
    return sum((x-y)**2 for x,y in zip(a,b)) ** 0.5


def get_tracker_metadata(tracker, sdk_version: str) -> dict[str, Any]:
    meta: dict[str, Any] = {
        'sdk_version': sdk_version,
        'address': str(getattr(tracker, 'address', '')),
        'model': str(getattr(tracker, 'model', '')),
        'device_name': str(getattr(tracker, 'device_name', '')),
        'serial_number': str(getattr(tracker, 'serial_number', '')),
        'firmware_version': str(getattr(tracker, 'firmware_version', '')),
        'runtime_version': str(getattr(tracker, 'runtime_version', '')),
        'gaze_output_frequency_hz': None,
        'available_gaze_output_frequencies_hz': None,
        'eye_tracking_mode': None,
        'device_capabilities': None,
        'display_area': None,
    }
    try:
        meta['gaze_output_frequency_hz'] = float(tracker.get_gaze_output_frequency())
    except Exception as exc:
        meta['gaze_output_frequency_error'] = str(exc)
    try:
        values = tracker.get_all_gaze_output_frequencies()
        meta['available_gaze_output_frequencies_hz'] = [float(x) for x in values]
    except Exception:
        pass
    try:
        meta['eye_tracking_mode'] = str(tracker.get_eye_tracking_mode())
    except Exception:
        pass
    try:
        meta['device_capabilities'] = [str(x) for x in getattr(tracker, 'device_capabilities', [])]
    except Exception:
        pass
    try:
        area = tracker.get_display_area()
        top_left = _point3(getattr(area, 'top_left', None))
        top_right = _point3(getattr(area, 'top_right', None))
        bottom_left = _point3(getattr(area, 'bottom_left', None))
        bottom_right = _point3(getattr(area, 'bottom_right', None))
        meta['display_area'] = {
            'top_left_ucs_mm': top_left,
            'top_right_ucs_mm': top_right,
            'bottom_left_ucs_mm': bottom_left,
            'bottom_right_ucs_mm': bottom_right,
            'width_mm': _distance(top_left, top_right),
            'height_mm': _distance(top_left, bottom_left),
        }
    except Exception as exc:
        meta['display_area_error'] = str(exc)
    return meta


def json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k,v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if hasattr(value, '_asdict'):
        return json_safe(value._asdict())
    if hasattr(value, '__dict__'):
        return json_safe(vars(value))
    return str(value)


def _validity(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {'true', '1', 'valid', 'yes'}:
            return True
        if text in {'false', '0', 'invalid', 'no'}:
            return False
    return None


def run_tobii_precheck(tr, tracker, duration_s: float = 2.5) -> dict[str, Any]:
    """Short official-style gaze subscription before the experiment.

    This does not alter calibration, tracking mode, display area, or sampling frequency.
    It only verifies that gaze packages are arriving and summarizes the stream.
    """
    duration_s = max(1.0, float(duration_s))
    lock = threading.Lock()
    samples: list[dict[str, Any]] = []

    def callback(data):
        with lock:
            samples.append(json_safe(data))

    tracker.subscribe_to(tr.EYETRACKER_GAZE_DATA, callback, as_dictionary=True)
    try:
        time.sleep(duration_s)
    finally:
        tracker.unsubscribe_from(tr.EYETRACKER_GAZE_DATA, callback)

    with lock:
        rows = list(samples)
    if not rows:
        raise RuntimeError(
            f'TX300 precheck received no gaze samples during {duration_s:.1f} seconds. '
            'Check tracker connection, calibration environment, and Tobii runtime/network configuration.'
        )

    device_times: list[int] = []
    system_times: list[int] = []
    both_known = 0
    both_invalid = 0
    left_valid = 0
    right_valid = 0
    for row in rows:
        try:
            device_times.append(int(row['device_time_stamp']))
        except Exception:
            pass
        try:
            system_times.append(int(row['system_time_stamp']))
        except Exception:
            pass
        lv = _validity(row.get('left_gaze_point_validity'))
        rv = _validity(row.get('right_gaze_point_validity'))
        if lv is True:
            left_valid += 1
        if rv is True:
            right_valid += 1
        if lv is not None and rv is not None:
            both_known += 1
            both_invalid += int((not lv) and (not rv))

    intervals: list[int] = []
    timeline = device_times if len(device_times) >= 2 else system_times
    for a, b in zip(timeline, timeline[1:]):
        delta = b - a
        if delta > 0:
            intervals.append(delta)

    effective_hz = None
    if len(timeline) >= 2 and timeline[-1] > timeline[0]:
        effective_hz = (len(timeline) - 1) * 1_000_000.0 / (timeline[-1] - timeline[0])

    median_interval_ms = statistics.median(intervals) / 1000.0 if intervals else None
    max_gap_ms = max(intervals) / 1000.0 if intervals else None
    return {
        'duration_s': duration_s,
        'sample_count': len(rows),
        'effective_sampling_hz': effective_hz,
        'median_interval_ms': median_interval_ms,
        'max_gap_ms': max_gap_ms,
        'left_valid_fraction': left_valid / len(rows),
        'right_valid_fraction': right_valid / len(rows),
        'both_invalid_fraction': None if both_known == 0 else both_invalid / both_known,
        'device_timestamp_count': len(device_times),
        'system_timestamp_count': len(system_times),
    }


from tobii_recording import NullDiagnostics, TobiiRecorder, TobiiDiagnostics


class TobiiTracker:
    """Manage tracker selection, precheck, recording and diagnostics."""

    def __init__(self, raw_gaze_path: Path, diagnostics_path: Path | None = None,
                 tracker=None, recording=None):
        self.tr = load_tobii_research()
        self.sdk_version = tobii_sdk_version(self.tr)
        assert_tx300_compatible_sdk(self.sdk_version)

        if tracker is not None:
            # Reuse the exact SDK object returned by the selector. Performing a
            # second discovery here can transiently return an empty list and
            # incorrectly reject a device the operator just selected.
            self.trackers = [tracker]
            self.tracker = tracker
        else:
            self.trackers = find_trackers(self.tr)
            if not self.trackers:
                raise RuntimeError(
                    "No Tobii eye tracker found. Check TX300 power, Tobii Runtime, "
                    "network connection, and Eye Tracker Manager."
                )
            self.tracker = self.trackers[0]
        self.metadata = get_tracker_metadata(self.tracker, self.sdk_version)
        self.recording_start_system_us: int | None = None
        self.recording_start_wall_iso: str | None = None

        from recording_storage import GazeSink
        self.recorder = TobiiRecorder(
            self.tr,
            self.tracker,
            Path(raw_gaze_path),
            writer=GazeSink(recording) if recording is not None else None,
        )

        if diagnostics_path is not None:
            self.diagnostics = TobiiDiagnostics(
                self.tr,
                self.tracker,
                Path(diagnostics_path),
                sink=recording,
            )
        else:
            self.diagnostics = NullDiagnostics()

    def precheck(self, duration_s: float = 2.5) -> dict[str, Any]:
        return run_tobii_precheck(
            self.tr,
            self.tracker,
            duration_s=duration_s,
        )

    def start(self, diagnostics: bool = True) -> None:
        self.recording_start_wall_iso = datetime.now().astimezone().isoformat()
        self.recording_start_system_us = int(self.tr.get_system_time_stamp())
        if diagnostics:
            self.diagnostics.start()
        try:
            self.recorder.start()
        except BaseException:
            if diagnostics:
                self.diagnostics.stop()
            raise

    def stop(self) -> None:
        try:
            self.recorder.stop()
        finally:
            self.diagnostics.stop()

    def stats(self) -> dict[str, Any]:
        return {
            "tracker": self.metadata,
            "recording": self.recorder.stats(),
            "diagnostics": self.diagnostics.stats(),
        }
