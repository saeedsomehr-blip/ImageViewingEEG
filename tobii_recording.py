from __future__ import annotations

import json
import math
import queue
import threading
import time
from bisect import bisect_right
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

STUDIO_FIELDS = [
    'ExportDate','StudioVersionRec','StudioProjectName','StudioTestName','ParticipantName','RecordingName','RecordingDate','RecordingDuration','RecordingResolution','PresentationSequence','FixationFilter',
    'MediaName','MediaPosX (ADCSpx)','MediaPosY (ADCSpx)','MediaWidth','MediaHeight',
    'SegmentName','SegmentStart','SegmentEnd','SegmentDuration','SceneName','SceneSegmentStart','SceneSegmentEnd','SceneSegmentDuration',
    'RecordingTimestamp','LocalTimeStamp','EyeTrackerTimestamp',
    'MouseEventIndex','MouseEvent','MouseEventX (ADCSpx)','MouseEventY (ADCSpx)','MouseEventX (MCSpx)','MouseEventY (MCSpx)',
    'KeyPressEventIndex','KeyPressEvent','StudioEventIndex','StudioEvent','StudioEventData','ExternalEventIndex','ExternalEvent','ExternalEventValue','EventMarkerValue',
    'FixationIndex','SaccadeIndex','GazeEventType','GazeEventDuration','FixationPointX (MCSpx)','FixationPointY (MCSpx)','SaccadicAmplitude','AbsoluteSaccadicDirection','RelativeSaccadicDirection',
    *(['AOI[shoe]Hit','AOI[face]Hit','AOI[logo]Hit','AOI[shoe logo]Hit'] * 15),
    'GazePointIndex','GazePointLeftX (ADCSpx)','GazePointLeftY (ADCSpx)','GazePointRightX (ADCSpx)','GazePointRightY (ADCSpx)','GazePointX (ADCSpx)','GazePointY (ADCSpx)',
    'GazePointX (MCSpx)','GazePointY (MCSpx)','GazePointLeftX (ADCSmm)','GazePointLeftY (ADCSmm)','GazePointRightX (ADCSmm)','GazePointRightY (ADCSmm)',
    'StrictAverageGazePointX (ADCSmm)','StrictAverageGazePointY (ADCSmm)',
    'EyePosLeftX (ADCSmm)','EyePosLeftY (ADCSmm)','EyePosLeftZ (ADCSmm)','EyePosRightX (ADCSmm)','EyePosRightY (ADCSmm)','EyePosRightZ (ADCSmm)',
    'CamLeftX','CamLeftY','CamRightX','CamRightY','DistanceLeft','DistanceRight','PupilLeft','PupilRight','ValidityLeft','ValidityRight','IRMarkerCount','IRMarkerID','PupilGlassesRight',
]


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


class AsyncJsonlWriter:
    def __init__(self, path: Path, flush_every: int = 250) -> None:
        self.path = path
        self.flush_every = max(1, int(flush_every))
        self.queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self.thread: threading.Thread | None = None
        self.error: str | None = None
        self.written = 0
        self._sentinel = object()

    def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.thread = threading.Thread(target=self._run, name='gaze-jsonl-writer', daemon=True)
        self.thread.start()

    def put(self, item: Any) -> None:
        self.queue.put(item)

    def stop(self) -> None:
        if self.thread is None:
            return
        self.queue.put(self._sentinel)
        self.thread.join(timeout=15.0)
        if self.thread.is_alive():
            raise RuntimeError('Raw gaze writer did not stop within 15 seconds.')
        if self.error:
            raise RuntimeError(f'Raw gaze writer failed: {self.error}')

    def _run(self) -> None:
        try:
            with self.path.open('w', encoding='utf-8', buffering=1024*1024) as handle:
                since_flush = 0
                while True:
                    item = self.queue.get()
                    if item is self._sentinel:
                        break
                    handle.write(json.dumps(item, ensure_ascii=False, separators=(',', ':'), allow_nan=True) + '\n')
                    self.written += 1
                    since_flush += 1
                    if since_flush >= self.flush_every:
                        handle.flush()
                        since_flush = 0
                handle.flush()
        except Exception as exc:
            self.error = repr(exc)


class TobiiRecorder:
    produces_gaze_file = True
    source = 'tobii'

    def __init__(self, tr, tracker, raw_jsonl: Path, flush_every: int = 250, writer=None) -> None:
        self.tr = tr
        self.tracker = tracker
        self.writer = writer if writer is not None else AsyncJsonlWriter(raw_jsonl, flush_every)
        self.received = 0
        self.started = False
        self._lock = threading.Lock()
        self._accepting = False
        self.unsubscribe_error: str | None = None
        self.unsubscribe_timed_out = False

    def _callback(self, gaze_data: dict[str, Any]) -> None:
        arrival_ns = time.perf_counter_ns()
        with self._lock:
            if not self._accepting:
                return
            self.received += 1
            index = self.received
            # Enqueue before releasing the acceptance lock so shutdown cannot
            # close the recording between accepting and queueing a sample.
            self.writer.put({
                'source': 'tobii',
                'sample_index': index,
                'host_arrival_perf_ns': arrival_ns,
                'data': gaze_data if hasattr(self.writer, 'recording') else json_safe(gaze_data),
            })

    def start(self) -> None:
        self.writer.start()
        try:
            # Official Tobii Pro SDK pattern: subscribe once with as_dictionary=True.
            with self._lock:
                self._accepting = True
            self.tracker.subscribe_to(self.tr.EYETRACKER_GAZE_DATA, self._callback, as_dictionary=True)
            self.started = True
        except Exception:
            with self._lock:
                self._accepting = False
            self.writer.stop()
            raise

    def stop(self, unsubscribe_timeout_s: float = 3.0) -> None:
        # Stop accepting callbacks first so the JSONL queue has a fixed end.
        # Some legacy Tobii runtimes can block inside unsubscribe_from; perform
        # that SDK call with a bound, but always flush the raw writer.
        with self._lock:
            self._accepting = False
        if self.started:
            finished = threading.Event()

            def unsubscribe() -> None:
                try:
                    self.tracker.unsubscribe_from(
                        self.tr.EYETRACKER_GAZE_DATA, self._callback
                    )
                except Exception as exc:
                    self.unsubscribe_error = repr(exc)
                finally:
                    finished.set()

            threading.Thread(
                target=unsubscribe,
                name='tobii-gaze-unsubscribe',
                daemon=True,
            ).start()
            self.unsubscribe_timed_out = not finished.wait(
                timeout=max(0.1, float(unsubscribe_timeout_s))
            )
            self.started = False
        # This is the data-safety step: it drains queued samples, flushes, and
        # closes raw_gaze.jsonl even if the legacy SDK unsubscribe got stuck.
        self.writer.stop()

    def stats(self) -> dict[str, Any]:
        return {
            'source': self.source,
            'received_samples': self.received,
            'written_samples': self.writer.written,
            'writer_error': self.writer.error,
            'unsubscribe_timed_out': self.unsubscribe_timed_out,
            'unsubscribe_error': self.unsubscribe_error,
        }


class TobiiDiagnostics:
    """Optional subscriptions to official diagnostic/time-sync streams when available in the installed legacy SDK."""
    def __init__(self, tr, tracker, output_path: Path, sink=None) -> None:
        self.tr = tr
        self.tracker = tracker
        self.output_path = output_path
        self.records: list[dict[str, Any]] = []
        self.subscriptions: list[tuple[Any, Callable]] = []
        self.lock = threading.Lock()
        self.accepting = False
        self.unsubscribe_timed_out = False
        self.sink = sink
        self.counts = {}

    def _record(self, record):
        kind = record.get('kind', 'unknown')
        self.counts[kind] = self.counts.get(kind, 0) + 1
        if self.sink is not None:
            self.sink.put({'event_type': 'diagnostic', **record})
        else:
            self.records.append(record)

    def _make_callback(self, label: str):
        def callback(data):
            with self.lock:
                if not self.accepting:
                    return
                self._record({
                    'kind': label,
                    'host_arrival_perf_ns': time.perf_counter_ns(),
                    'data': data,
                })
        return callback

    def start(self, include_time_sync: bool = True, include_diagnostics: bool = True) -> None:
        with self.lock:
            self.accepting = True
        names = []
        if include_time_sync:
            names.append(('time_sync', 'EYETRACKER_TIME_SYNCHRONIZATION_DATA'))
        if include_diagnostics:
            names.extend([
                ('buffer_overflow', 'EYETRACKER_NOTIFICATION_STREAM_BUFFER_OVERFLOW'),
                ('connection_lost', 'EYETRACKER_NOTIFICATION_CONNECTION_LOST'),
                ('connection_restored', 'EYETRACKER_NOTIFICATION_CONNECTION_RESTORED'),
                ('stream_error', 'EYETRACKER_STREAM_ERRORS'),
                ('device_fault', 'EYETRACKER_NOTIFICATION_DEVICE_FAULTS'),
                ('device_warning', 'EYETRACKER_NOTIFICATION_DEVICE_WARNINGS'),
                ('frequency_changed', 'EYETRACKER_NOTIFICATION_GAZE_OUTPUT_FREQUENCY_CHANGED'),
                ('display_area_changed', 'EYETRACKER_NOTIFICATION_DISPLAY_AREA_CHANGED'),
            ])
        for label, constant_name in names:
            constant = getattr(self.tr, constant_name, None)
            if constant is None:
                continue
            callback = self._make_callback(label)
            try:
                self.tracker.subscribe_to(constant, callback, as_dictionary=True)
                self.subscriptions.append((constant, callback))
            except Exception as exc:
                with self.lock:
                    self._record({'kind': 'subscription_warning', 'stream': constant_name, 'error': str(exc)})

    def stop(self, unsubscribe_timeout_s: float = 3.0) -> None:
        with self.lock:
            self.accepting = False
        subscriptions = list(reversed(self.subscriptions))
        self.subscriptions.clear()

        finished = threading.Event()

        def unsubscribe_all() -> None:
            for constant, callback in subscriptions:
                try:
                    self.tracker.unsubscribe_from(constant, callback)
                except Exception as exc:
                    with self.lock:
                        self._record({
                            'kind': 'unsubscribe_warning', 'error': str(exc)
                        })
            finished.set()

        if subscriptions:
            threading.Thread(
                target=unsubscribe_all,
                name='tobii-diagnostics-unsubscribe',
                daemon=True,
            ).start()
            self.unsubscribe_timed_out = not finished.wait(
                timeout=max(0.1, float(unsubscribe_timeout_s))
            )
            if self.unsubscribe_timed_out:
                with self.lock:
                    self._record({
                        'kind': 'unsubscribe_warning',
                        'error': 'Diagnostic stream unsubscribe exceeded the shutdown timeout.',
                    })

        if self.sink is not None:
            return
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            records = list(self.records)
        with self.output_path.open('w', encoding='utf-8') as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False, separators=(',', ':'), allow_nan=True) + '\n')

    def stats(self) -> dict[str, Any]:
        if self.sink is not None:
            with self.lock:
                return {'event_counts': dict(self.counts), 'records': sum(self.counts.values()),
                        'unsubscribe_timed_out': self.unsubscribe_timed_out}
        counts: dict[str,int] = {}
        with self.lock:
            for row in self.records:
                kind = str(row.get('kind','unknown'))
                counts[kind] = counts.get(kind,0) + 1
        return {
            'event_counts': counts,
            'records': len(self.records),
            'unsubscribe_timed_out': self.unsubscribe_timed_out,
        }


class NullDiagnostics:
    def start(self, **kwargs) -> None: pass
    def stop(self) -> None: pass
    def stats(self) -> dict[str, Any]: return {'event_counts': {}, 'records': 0}


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _pair(value: Any) -> tuple[float | None, float | None]:
    try:
        return _finite(value[0]), _finite(value[1])
    except Exception:
        return None, None


def _triple(value: Any) -> tuple[float | None, float | None, float | None]:
    try:
        return _finite(value[0]), _finite(value[1]), _finite(value[2])
    except Exception:
        return None, None, None


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        value = value.strip().lower()
        if value in {'true', '1', 'valid', 'yes'}:
            return True
        if value in {'false', '0', 'invalid', 'no'}:
            return False
    return None


def _px(norm: float | None, size: int) -> float | None:
    return None if norm is None else norm * float(size)


def _mm_x(norm: float | None, width_mm: float | None) -> float | None:
    return None if norm is None or width_mm is None else norm * width_mm


def _studio_mm_y(norm: float | None, height_mm: float | None) -> float | None:
    """Studio's ADCS millimetres increase downward in the supplied sample."""
    return None if norm is None or height_mm is None else norm * height_mm


def _available_eye_average(left_xy, right_xy, left_valid, right_valid):
    points = []
    if left_xy[0] is not None and left_xy[1] is not None and left_valid is not False:
        points.append(left_xy)
    if right_xy[0] is not None and right_xy[1] is not None and right_valid is not False:
        points.append(right_xy)
    if not points:
        return None, None
    return sum(point[0] for point in points) / len(points), sum(point[1] for point in points) / len(points)


def _iter_jsonl_records(path: Path):
    """Read gaze only, including the mixed session and legacy raw formats."""
    from recording_storage import read_records
    for record in read_records(path):
        if record.get('event_type') in (None, 'gaze') and isinstance(record.get('data'), dict):
            yield record


def _studio_date(value: datetime) -> str:
    return f'{value.month}/{value.day}/{value.year}'


def _raw_validity(value: Any) -> int | str | None:
    """Only accept an explicitly recorded Studio 0..4 legacy validity.

    The Pro SDK supplies per-signal booleans. A boolean cannot recover the
    Tobii Studio binocular validity class (0..4), so leave it blank.
    """
    if isinstance(value, bool) or value is None or value == '':
        return None
    if isinstance(value, int) and 0 <= value <= 4:
        return value
    if isinstance(value, str) and value.strip() in {'0', '1', '2', '3', '4'}:
        return int(value.strip())
    return None


def _strict_average(left, right, left_valid, right_valid):
    if left_valid is True and right_valid is True:
        if left[0] is not None and left[1] is not None and right[0] is not None and right[1] is not None:
            return ((left[0] + right[0]) / 2.0, (left[1] + right[1]) / 2.0)
    return (None, None)


class StudioTaskContext:
    """Join samples to visible-image intervals without labelling question time."""

    def __init__(self, trials, manifest, screen_size, start_us):
        self.manifest = manifest
        self.screen_size = screen_size
        self.start_us = start_us
        self.sdk_trials = sorted((trial for trial in trials if trial.get('image_onset_tobii_us') is not None),
                                 key=lambda trial: trial['image_onset_tobii_us'])
        self.sdk_starts = [trial['image_onset_tobii_us'] for trial in self.sdk_trials]
        self.perf_trials = sorted((trial for trial in trials if trial.get('image_onset_perf_ns') is not None),
                                  key=lambda trial: trial['image_onset_perf_ns'])
        self.perf_starts = [trial['image_onset_perf_ns'] for trial in self.perf_trials]

    def enrich(self, record):
        stamp = (record.get('data') or {}).get('system_time_stamp')
        if stamp is not None and self.sdk_starts:
            trials, starts, end_key = self.sdk_trials, self.sdk_starts, 'image_offset_tobii_us'
        else:
            stamp = record.get('host_arrival_perf_ns')
            trials, starts, end_key = self.perf_trials, self.perf_starts, 'image_offset_perf_ns'
        if stamp is None or not starts:
            return record
        index = bisect_right(starts, stamp) - 1
        if index < 0:
            return record
        trial = trials[index]
        end = trial.get(end_key)
        # Missing offset is deliberately left unlabelled, not extended over
        # an unknown interval after a process termination.
        if end is None or stamp >= end:
            return record
        geometry = self.manifest.get(trial['section'].lower() + '_image_geometry', {}).get(trial['image_id'], {})
        width, height = geometry.get('display_size', (None, None))
        x = None if width is None else (self.screen_size[0] - width) / 2
        y = None if height is None else (self.screen_size[1] - height) / 2
        result = dict(record)
        result.update(media_name=trial['image_id'], segment_name=trial['section'], scene_name=trial['section'],
                      media_pos_x_adcs_px=x, media_pos_y_adcs_px=y, media_width=width, media_height=height,
                      presentation_sequence=trial.get('image_order'))
        if end_key == 'image_offset_tobii_us' and self.start_us is not None:
            result.update(segment_start=(starts[index] - self.start_us) / 1000,
                          segment_end=(end - self.start_us) / 1000,
                          segment_duration=(end - starts[index]) / 1000)
        return result


def iter_studio_rows(
    raw_jsonl: Path,
    *,
    participant: str,
    recording_name: str,
    recording_start_system_us: int | None,
    recording_start_wall_iso: str,
    screen_size: tuple[int, int],
    tracker_metadata: dict[str, Any] | None,
    studio_version: str = '',
    studio_project_name: str = '',
    studio_test_name: str = '',
    recording_duration: int | float | str | None = None,
    fixation_filter: str = '',
    presentation_sequence: str | int | None = None,
    trials=(), manifest=None,
    record_iter=None, context=None,
):
    """Write the 145-column schema of the supplied Tobii Studio workbook.

    Image/section information is joined from task intervals. Unsupported
    Studio validity classes, AOI hits and precomputed fixation/saccade fields
    remain blank, preserving the original schema without invented data.
    """
    screen_w, screen_h = screen_size
    display_area = (tracker_metadata or {}).get('display_area') or {}
    width_mm = _finite(display_area.get('width_mm'))
    height_mm = _finite(display_area.get('height_mm'))
    try:
        wall_start = datetime.fromisoformat(recording_start_wall_iso)
    except Exception:
        wall_start = datetime.now().astimezone()
    export_date = _studio_date(datetime.now().astimezone())
    recording_date = _studio_date(wall_start)
    resolution = f'{screen_w} x {screen_h}'
    context = context if context is not None else StudioTaskContext(trials, manifest or {}, screen_size, recording_start_system_us)
    records = record_iter if record_iter is not None else _iter_jsonl_records(Path(raw_jsonl))
    for record in records:
        record = context.enrich(record)
        data = record.get('data') or {}
        try:
            system_ts = int(data['system_time_stamp'])
        except (KeyError, TypeError, ValueError):
            system_ts = None
        try:
            device_ts = int(data['device_time_stamp'])
        except (KeyError, TypeError, ValueError):
            device_ts = None
        relative_ms = None if system_ts is None or recording_start_system_us is None else (system_ts - int(recording_start_system_us)) / 1000.0
        local_ts = '' if relative_ms is None else (wall_start + timedelta(milliseconds=relative_ms)).strftime('%H:%M:%S.%f')[:-3]
        left_norm = _pair(data.get('left_gaze_point_on_display_area'))
        right_norm = _pair(data.get('right_gaze_point_on_display_area'))
        left_valid_raw = _raw_validity(record.get('studio_validity_left'))
        right_valid_raw = _raw_validity(record.get('studio_validity_right'))
        left_valid = _bool(data.get('left_gaze_point_validity'))
        right_valid = _bool(data.get('right_gaze_point_validity'))
        average = _available_eye_average(left_norm, right_norm, left_valid, right_valid)
        strict = _strict_average(left_norm, right_norm, left_valid, right_valid)
        left_ucs = _triple(data.get('left_gaze_origin_in_user_coordinate_system'))
        right_ucs = _triple(data.get('right_gaze_origin_in_user_coordinate_system'))
        # Studio's CamLeft/CamRight values are not represented in the Pro
        # SDK gaze payload.  Keep them blank instead of relabeling trackbox
        # coordinates as camera coordinates.
        aoi_hits = record.get('studio_aoi_hits')
        if aoi_hits is None:
            flat_aoi = [''] * 60
        elif isinstance(aoi_hits, (list, tuple)) and len(aoi_hits) == 60:
            flat_aoi = list(aoi_hits)
        else:
            raise ValueError('studio_aoi_hits must contain exactly 60 positional values')
        event = record.get('studio_event') or {}
        row = [
            export_date, studio_version, studio_project_name, studio_test_name, participant, recording_name,
            recording_date, recording_duration if recording_duration is not None else '', resolution,
            record.get('presentation_sequence', presentation_sequence if presentation_sequence is not None else ''), fixation_filter,
            record.get('media_name', ''), record.get('media_pos_x_adcs_px', ''), record.get('media_pos_y_adcs_px', ''),
            record.get('media_width', ''), record.get('media_height', ''), record.get('segment_name', ''),
            record.get('segment_start', ''), record.get('segment_end', ''), record.get('segment_duration', ''),
            record.get('scene_name', ''), record.get('scene_segment_start', ''), record.get('scene_segment_end', ''), record.get('scene_segment_duration', ''),
            '' if relative_ms is None else round(relative_ms), local_ts, '' if device_ts is None else device_ts,
            record.get('mouse_event_index', ''), record.get('mouse_event', ''), record.get('mouse_event_x_adcs_px', ''), record.get('mouse_event_y_adcs_px', ''),
            record.get('mouse_event_x_mcs_px', ''), record.get('mouse_event_y_mcs_px', ''), record.get('key_press_event_index', ''), record.get('key_press_event', ''),
            record.get('studio_event_index', event.get('index', '')), event.get('event', ''), event.get('data', ''),
            record.get('external_event_index', ''), record.get('external_event', ''), record.get('external_event_value', ''), record.get('event_marker_value', ''),
            record.get('fixation_index', ''), record.get('saccade_index', ''), record.get('gaze_event_type', ''), record.get('gaze_event_duration', ''),
            record.get('fixation_point_x_mcs_px', ''), record.get('fixation_point_y_mcs_px', ''), record.get('saccadic_amplitude', ''),
            record.get('absolute_saccadic_direction', ''), record.get('relative_saccadic_direction', ''),
            *flat_aoi,
            record.get('gaze_point_index', record.get('sample_index', '')), _px(left_norm[0], screen_w), _px(left_norm[1], screen_h),
            _px(right_norm[0], screen_w), _px(right_norm[1], screen_h), _px(average[0], screen_w), _px(average[1], screen_h),
            record.get('gaze_point_x_mcs_px', ''), record.get('gaze_point_y_mcs_px', ''), _mm_x(left_norm[0], width_mm), _studio_mm_y(left_norm[1], height_mm),
            _mm_x(right_norm[0], width_mm), _studio_mm_y(right_norm[1], height_mm), _mm_x(strict[0], width_mm), _studio_mm_y(strict[1], height_mm),
            left_ucs[0], left_ucs[1], left_ucs[2], right_ucs[0], right_ucs[1], right_ucs[2],
            '', '', '', '', record.get('distance_left', ''), record.get('distance_right', ''),
            _finite(data.get('left_pupil_diameter')), _finite(data.get('right_pupil_diameter')),
            left_valid_raw, right_valid_raw, record.get('ir_marker_count', ''), record.get('ir_marker_id', ''), record.get('pupil_glasses_right', ''),
        ]
        if len(row) != len(STUDIO_FIELDS):
            raise RuntimeError(f'Studio export row has {len(row)} cells; expected {len(STUDIO_FIELDS)}')
        yield row


def export_studio_xlsx(raw_jsonl: Path, output_xlsx: Path, **kwargs) -> int:
    from itertools import chain

    from xlsx_output import SharedString, write_xlsx
    duration = kwargs.get('recording_duration')
    strings = None
    if duration is not None:
        # The live exporter uses this same text reference to fill duration
        # without regenerating every already-compressed sample row.
        strings = [str(duration)]
        kwargs['recording_duration'] = SharedString(0)
    counts = write_xlsx(output_xlsx, [('Data', chain([STUDIO_FIELDS], iter_studio_rows(raw_jsonl, **kwargs)))], shared_strings=strings)
    return sum(counts.values())
