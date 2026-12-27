"""Custom 16-point calibration for a Tobii Pro TX300.

This is a Python replacement for mainCalib.m/tobi_calibration.m.  It uses
PsychoPy for presentation and the official Tobii Pro SDK Python binding for
tracker access and screen-based calibration.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
from psychopy import core, event, visual
from scipy.io import savemat

try:
    import tobii_research as tr
except ImportError as exc:
    raise SystemExit(
        "The Tobii Pro SDK Python binding is missing. Install the Tobii Pro "
        "SDK for Python so that 'import tobii_research' works."
    ) from exc


# Values copied from the MATLAB program.
GAZE_OUTPUT_FREQUENCY_HZ = 250.0
REFERENCE_RESOLUTION = np.array((1920.0, 1080.0))
GRID_X_PIXELS = np.linspace(376.0, 376.0 + 1199.0, 4)
GRID_Y_PIXELS = np.linspace(143.0, 143.0 + 834.0, 4)
CALIBRATION_POINTS = tuple(
    (float(x / REFERENCE_RESOLUTION[0]), float(y / REFERENCE_RESOLUTION[1]))
    for y in GRID_Y_PIXELS
    for x in GRID_X_PIXELS
)
TARGET_OUTER_DIAMETER_PIXELS = 30.0
TARGET_INNER_DIAMETER_PIXELS = 15.0
TARGET_PRESENTATION_SECONDS = 1.0
BACKGROUND_RGB255 = (128, 128, 128)
TRACK_BOX_LOWER_BOUND = 0.15
TRACK_BOX_UPPER_BOUND = 0.85


def task_display_screen_index() -> int:
    """Backward-compatible standalone default; callers should pass screen_index."""
    return 1

# Preserve the original MATLAB artwork location and add portable fallbacks.
LOCAL_LIVE_CHECK_IMAGE_PATHS = (
    Path(__file__).resolve().parent / "FaceA008.png",
    Path(__file__).resolve().parent / "calib complete" / "calibration" / "FaceA008.png",
)


class UserAbort(Exception):
    """Raised when Escape is pressed."""


class SdkCallAbandoned(UserAbort):
    """Raised when the user aborts while a daemonized SDK call is in flight."""


class SdkCallTimedOut(RuntimeError):
    """Raised when a blocking Tobii SDK operation exceeds its safety timeout."""


class LatestGaze:
    """Thread-safe holder for the most recent Tobii gaze sample."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sample: dict | None = None

    def callback(self, sample: dict) -> None:
        with self._lock:
            self._sample = sample

    def get(self) -> dict | None:
        with self._lock:
            return None if self._sample is None else dict(self._sample)

    def clear(self) -> None:
        with self._lock:
            self._sample = None


def normalized_to_pixels(point: Sequence[float], window_size: Sequence[int]) -> tuple[float, float]:
    """Convert Tobii top-left normalized coordinates to PsychoPy pixel units."""
    width, height = window_size
    return ((point[0] - 0.5) * width, (0.5 - point[1]) * height)


def is_valid(sample: dict, key: str) -> bool:
    """Interpret Tobii's integer/bool validity fields."""
    try:
        return bool(sample.get(key, False))
    except (TypeError, ValueError):
        return False


def usable_point(point: object) -> bool:
    if point is None or len(point) < 2:  # type: ignore[arg-type]
        return False
    try:
        return bool(np.isfinite(point[0]) and np.isfinite(point[1]))  # type: ignore[index]
    except (TypeError, ValueError):
        return False


def find_live_check_image() -> Path | None:
    for path in LOCAL_LIVE_CHECK_IMAGE_PATHS:
        if path.is_file():
            return path
    return None


def wait_with_escape(seconds: float) -> None:
    clock = core.Clock()
    while clock.getTime() < seconds:
        if event.getKeys(keyList=["escape", "q"]):
            raise UserAbort
        core.wait(0.01)


def run_responsive_sdk_call(
    window: visual.Window,
    operation,
    *,
    status_text: str | None = None,
    timeout_seconds: float = 20.0,
):
    """Run a blocking SDK call without freezing PsychoPy's event loop.

    Tobii's calibration methods are synchronous and provide no cancellation
    API. A daemon worker lets the display remain responsive and bounds a lost
    device/network call. Q/Escape abandons the run rather than leaving a frozen
    fullscreen window.
    """
    result: dict[str, object] = {}
    finished = threading.Event()

    def worker() -> None:
        try:
            result["value"] = operation()
        except BaseException as exc:
            result["error"] = exc
        finally:
            finished.set()

    if status_text:
        visual.TextStim(
            window,
            text=status_text,
            height=20,
            units="pix",
            color=(200, 200, 200),
            colorSpace="rgb255",
            autoLog=False,
        ).draw()
        window.flip()

    thread = threading.Thread(target=worker, name="tobii-calibration-sdk-call", daemon=True)
    thread.start()
    clock = core.Clock()
    while not finished.wait(0.01):
        if event.getKeys(keyList=["escape", "q"]):
            raise SdkCallAbandoned("Calibration aborted while a Tobii SDK call was in progress.")
        if clock.getTime() >= timeout_seconds:
            raise SdkCallTimedOut(
                f"Tobii SDK operation did not finish within {timeout_seconds:.0f} seconds. "
                "Check the tracker connection and Tobii runtime."
            )

    error = result.get("error")
    if error is not None:
        raise error
    return result.get("value")


def find_tracker():
    trackers = tr.find_all_eyetrackers()
    if not trackers:
        raise RuntimeError(
            "No Tobii Pro eye tracker was found. Check power, network, firmware, "
            "and Tobii Eye Tracker Manager."
        )

    print(f"Found {len(trackers)} Tobii eye tracker(s):")
    for number, tracker in enumerate(trackers, start=1):
        print(
            f"  [{number}] Address: {tracker.address}\n"
            f"      Name: {tracker.device_name}\n"
            f"      Serial number: {tracker.serial_number}\n"
            f"      Model: {tracker.model}\n"
            f"      Firmware version: {tracker.firmware_version}\n"
            f"      Runtime version: {tracker.runtime_version}"
        )

    # This matches the single-tracker assumption in the MATLAB code while
    # remaining deterministic when several devices are discoverable.
    tracker = trackers[0]
    print(f"Using tracker [1]: {tracker.address}")
    return tracker


def configure_frequency(tracker, frequency_hz: float = GAZE_OUTPUT_FREQUENCY_HZ) -> None:
    available = tuple(float(value) for value in tracker.get_all_gaze_output_frequencies())
    frequency_hz = float(frequency_hz)
    if frequency_hz not in available:
        raise RuntimeError(
            f"{frequency_hz:g} Hz is not supported by this tracker. "
            f"Available frequencies: {available}"
        )
    tracker.set_gaze_output_frequency(frequency_hz)
    print(f"Gaze output frequency: {tracker.get_gaze_output_frequency():g} Hz")


def draw_eye_in_track_box(
    eye_stim,
    point: object,
    color: str,
    box_width: float,
    box_height: float,
) -> None:
    if not usable_point(point):
        return
    # The horizontal flip reproduces the MATLAB positioning display.
    x = (0.5 - float(point[0])) * box_width  # type: ignore[index]
    y = (0.5 - float(point[1])) * box_height  # type: ignore[index]
    eye_stim.pos = (x, y)
    eye_stim.fillColor = color
    eye_stim.lineColor = color
    eye_stim.draw()


def positioning_guide(window: visual.Window, latest: LatestGaze) -> None:
    width, height = window.size
    box_width, box_height = width / 2.0, height / 2.0
    heading = visual.TextStim(
        window,
        text="When correctly positioned, press any key to start calibration.",
        pos=(0, height * 0.40),
        height=20,
        units="pix",
        color="red",
        autoLog=False,
    )
    distance_text = visual.TextStim(
        window,
        height=20,
        units="pix",
        color=(200, 200, 200),
        colorSpace="rgb255",
        autoLog=False,
    )
    track_box = visual.Rect(
        window,
        width=box_width,
        height=box_height,
        units="pix",
        fillColor=None,
        lineColor="red",
        lineWidth=3,
        autoLog=False,
    )
    left_eye = visual.Circle(window, radius=25, units="pix", autoLog=False)
    right_eye = visual.Circle(window, radius=25, units="pix", autoLog=False)

    event.clearEvents()
    while True:
        sample = latest.get()
        guide_color = "red"
        distances: list[float] = []

        left_origin_valid = bool(sample and is_valid(sample, "left_gaze_origin_validity"))
        right_origin_valid = bool(sample and is_valid(sample, "right_gaze_origin_validity"))
        left_track = sample.get("left_gaze_origin_in_trackbox_coordinate_system") if sample else None
        right_track = sample.get("right_gaze_origin_in_trackbox_coordinate_system") if sample else None

        if left_origin_valid and right_origin_valid and usable_point(left_track) and usable_point(right_track):
            left_inside = all(TRACK_BOX_LOWER_BOUND < float(v) < TRACK_BOX_UPPER_BOUND for v in left_track[:2])
            right_inside = all(TRACK_BOX_LOWER_BOUND < float(v) < TRACK_BOX_UPPER_BOUND for v in right_track[:2])
            if left_inside and right_inside:
                guide_color = "green"

        heading.draw()
        track_box.lineColor = guide_color
        track_box.draw()

        if sample:
            if left_origin_valid:
                draw_eye_in_track_box(left_eye, left_track, guide_color, box_width, box_height)
                left_user = sample.get("left_gaze_origin_in_user_coordinate_system")
                if left_user is not None and len(left_user) >= 3 and np.isfinite(left_user[2]):
                    distances.append(float(left_user[2]) / 10.0)
            if right_origin_valid:
                draw_eye_in_track_box(right_eye, right_track, guide_color, box_width, box_height)
                right_user = sample.get("right_gaze_origin_in_user_coordinate_system")
                if right_user is not None and len(right_user) >= 3 and np.isfinite(right_user[2]):
                    distances.append(float(right_user[2]) / 10.0)

        distance_value = f"{np.mean(distances):.2f}" if distances else "NaN"
        distance_text.text = f"Current distance to the eye tracker: {distance_value} cm."
        distance_text.pos = (0, -height * 0.35)
        distance_text.draw()
        window.flip()

        if sample:
            core.wait(0.05)

        keys = event.getKeys()
        if "escape" in keys or "q" in keys:
            raise UserAbort
        if keys:
            event.clearEvents()
            return


def draw_calibration_target(target_stims: Sequence[object], point: Sequence[float], window_size) -> None:
    pos = normalized_to_pixels(point, window_size)
    for target_stim in target_stims:
        target_stim.pos = pos
        target_stim.draw()


def make_calibration_target_stims(window: visual.Window) -> tuple:
    return (
        visual.Circle(
            window,
            radius=TARGET_OUTER_DIAMETER_PIXELS / 2.0,
            units="pix",
            fillColor="red",
            lineColor="red",
            autoLog=False,
        ),
        visual.Circle(
            window,
            radius=TARGET_INNER_DIAMETER_PIXELS / 2.0,
            units="pix",
            fillColor="white",
            lineColor="white",
            autoLog=False,
        ),
    )


def collect_points(
    calibration,
    window: visual.Window,
    point_indices: Iterable[int],
    target_stims: Sequence[object] | None = None,
) -> None:
    target_stims = target_stims or make_calibration_target_stims(window)
    for index in point_indices:
        point = CALIBRATION_POINTS[index]
        draw_calibration_target(target_stims, point, window.size)
        window.flip()
        wait_with_escape(TARGET_PRESENTATION_SECONDS)

        status = run_responsive_sdk_call(
            window,
            lambda p=point: calibration.collect_data(p[0], p[1]),
        )
        if status != tr.CALIBRATION_STATUS_SUCCESS:
            status = run_responsive_sdk_call(
                window,
                lambda p=point: calibration.collect_data(p[0], p[1]),
            )
        if status != tr.CALIBRATION_STATUS_SUCCESS:
            print(f"Warning: calibration collection failed twice at point {index + 1}: {point}")


def calibration_sample_is_used(sample) -> bool:
    return sample.validity == tr.VALIDITY_VALID_AND_USED


def calibration_eye_samples(point_result, eye_attribute: str) -> tuple:
    """Expose MATLAB-style per-eye arrays from the Python SDK 1.11 result."""
    if hasattr(point_result, eye_attribute):
        return tuple(getattr(point_result, eye_attribute))
    return tuple(
        getattr(calibration_sample, eye_attribute)
        for calibration_sample in point_result.calibration_samples
    )


def build_result_plot_stims(window: visual.Window, calibration_result, selected: set[int] | None = None) -> list:
    """Create the result plot once; callers can redraw the returned objects cheaply."""
    stims: list = []
    selected = selected or set()
    for index, point_result in enumerate(calibration_result.calibration_points):
        target = point_result.position_on_display_area
        target_pix = normalized_to_pixels(target, window.size)

        stims.append(visual.Circle(window, radius=7.5, pos=target_pix, units="pix", fillColor="white", lineColor="white", autoLog=False))
        stims.append(visual.Circle(
            window,
            radius=20,
            pos=target_pix,
            units="pix",
            fillColor="red",
            opacity=0.5,
            lineColor="yellow" if index in selected else None,
            lineWidth=4 if index in selected else 1,
            autoLog=False,
        ))

        for eye_samples, color in (
            (calibration_eye_samples(point_result, "left_eye"), "red"),
            (calibration_eye_samples(point_result, "right_eye"), "blue"),
        ):
            for sample in eye_samples:
                if not calibration_sample_is_used(sample):
                    continue
                mapped_pix = normalized_to_pixels(sample.position_on_display_area, window.size)
                stims.append(visual.Line(window, start=mapped_pix, end=target_pix, units="pix", lineColor=color, lineWidth=2, autoLog=False))
                stims.append(visual.Circle(window, radius=4.5, pos=mapped_pix, units="pix", fillColor=color, lineColor=color, autoLog=False))
    return stims


def build_selection_plot_stims(window: visual.Window, calibration_result) -> list:
    """Create SelectCalibPoint.m's static yellow result plot once."""
    stims: list = []
    for point_result in calibration_result.calibration_points:
        stims.extend(build_selection_point_stims(window, point_result))
    return stims


def build_selection_point_stims(window: visual.Window, point_result) -> list:
    """Create one point's selection primitives, allowing idle-time preparation."""
    stims: list = []
    yellow = "yellow"
    target_pix = normalized_to_pixels(point_result.position_on_display_area, window.size)
    stims.append(visual.Circle(window, radius=2.5, pos=target_pix, units="pix", fillColor=yellow, lineColor=yellow, autoLog=False))
    stims.append(visual.Circle(
        window,
        radius=20,
        pos=target_pix,
        units="pix",
        fillColor="red",
        opacity=0.5,
        lineColor=None,
        autoLog=False,
    ))
    for eye_samples in (
        calibration_eye_samples(point_result, "left_eye"),
        calibration_eye_samples(point_result, "right_eye"),
    ):
        for sample in eye_samples:
            if not calibration_sample_is_used(sample):
                continue
            mapped_pix = normalized_to_pixels(sample.position_on_display_area, window.size)
            stims.append(visual.Line(window, start=mapped_pix, end=target_pix, units="pix", lineColor=yellow, lineWidth=2, autoLog=False))
            stims.append(visual.Circle(window, radius=1.5, pos=mapped_pix, units="pix", fillColor=yellow, lineColor=yellow, autoLog=False))
    return stims


class _StimGroup:
    """Reusable vector draw group whose PsychoPy objects are constructed once."""

    def __init__(self, stims: Sequence[object]) -> None:
        self.stims = tuple(stims)

    def draw(self) -> None:
        for stim in self.stims:
            stim.draw()


def select_points(window: visual.Window, selection_plot) -> set[int] | None:
    """Select points; Space confirms and a second V cancels."""
    selected: set[int] = set()
    mouse = event.Mouse(win=window)
    mouse.setVisible(True)
    previous_down = False
    prompt = visual.TextStim(
        window,
        text="select points",
        pos=(0, -window.size[1] / 2.0 + 100),
        height=20,
        units="pix",
        color=(200, 200, 200),
        colorSpace="rgb255",
        autoLog=False,
    )
    selection_markers = [
        visual.Circle(
            window,
            radius=15,
            pos=normalized_to_pixels(point, window.size),
            units="pix",
            fillColor="yellow",
            lineColor=None,
            autoLog=False,
        )
        for point in CALIBRATION_POINTS
    ]

    def draw_selection() -> None:
        selection_plot.draw()
        for index, marker in enumerate(selection_markers):
            marker.fillColor = "red" if index in selected else "yellow"
            marker.draw()
        prompt.draw()

    event.clearEvents()
    draw_selection()
    window.flip()
    core.wait(0.5)

    while True:
        down = bool(mouse.getPressed()[0])
        if down and not previous_down:
            mouse_pos = np.asarray(mouse.getPos(), dtype=float)
            for index, point in enumerate(CALIBRATION_POINTS):
                point_pos = np.asarray(normalized_to_pixels(point, window.size))
                if np.all(np.abs(mouse_pos - point_pos) <= 20):
                    if index in selected:
                        selected.remove(index)
                    else:
                        selected.add(index)
                    draw_selection()
                    window.flip()
                    core.wait(0.7)
                    break
        previous_down = down

        keys = event.getKeys(keyList=["space", "q", "v", "escape"])
        if "q" in keys or "escape" in keys:
            raise UserAbort
        if "v" in keys:
            return None
        if "space" in keys:
            return selected
        core.wait(0.01)


def live_check(window: visual.Window, tracker, latest: LatestGaze, mode: str) -> None:
    """Match LiveCheck.m. X is a no-op; Z shows binocular-mean gaze trails."""
    if mode == "x":
        return
    image_path = find_live_check_image()
    if image_path is None:
        raise FileNotFoundError("Place FaceA008.png beside the calibration module for live check.")

    image = visual.ImageStim(window, image=str(image_path), units="pix")
    gaze_callback = latest.callback
    latest.clear()
    tracker.subscribe_to(tr.EYETRACKER_GAZE_DATA, gaze_callback, as_dictionary=True)
    trail_stims: list = []
    event.clearEvents()
    try:
        while True:
            sample = latest.get()
            if sample:
                right = sample.get("right_gaze_point_on_display_area")
                left = sample.get("left_gaze_point_on_display_area")
                if usable_point(right) and usable_point(left):
                    mean_x = float(np.mean((right[0], left[0]))) * REFERENCE_RESOLUTION[0]
                    mean_y = float(np.mean((right[1], left[1]))) * REFERENCE_RESOLUTION[1]
                    position = (mean_x - window.size[0] / 2.0, window.size[1] / 2.0 - mean_y)
                    trail_stims.append(
                        visual.Circle(
                            window,
                            radius=15,
                            pos=position,
                            units="pix",
                            fillColor=None,
                            lineColor="red",
                            lineWidth=10,
                            autoLog=False,
                        )
                    )

            keys = event.getKeys(keyList=["q", "c", "escape"])
            if "q" in keys or "escape" in keys:
                raise UserAbort
            if "c" in keys:
                trail_stims.clear()

            image.draw()
            for trail_stim in trail_stims:
                trail_stim.draw()
            window.flip()
            core.wait(0.05)
    finally:
        tracker.unsubscribe_from(tr.EYETRACKER_GAZE_DATA, gaze_callback)
        latest.clear()


def review_result(window: visual.Window, calibration_result, tracker, latest: LatestGaze) -> tuple[str, set[int]]:
    status = getattr(calibration_result, "status", "unknown")
    successful = status == tr.CALIBRATION_STATUS_SUCCESS
    points = tuple(getattr(calibration_result, "calibration_points", ()) or ())
    if successful:
        prompt_text = (
            "R: recalibrate all | T: accept | C: check calibration\n"
            "Z/X: image check | V: retry selected points | Q/Escape: cancel"
        )
        key_list = ["t", "r", "v", "z", "x", "c", "escape", "q"]
    else:
        prompt_text = (
            "This attempt did not report full calibration success.\n"
            "R: retry all points | Q/Escape: cancel. No automatic retry."
        )
        key_list = ["r", "escape", "q"]
    prompt = visual.TextStim(
        window, text=prompt_text, pos=(0, -window.size[1] * 0.45),
        height=20, units="pix", color=(200, 200, 200), colorSpace="rgb255",
        wrapWidth=window.size[0] * 0.95, autoLog=False,
    )
    status_stim = visual.TextStim(
        window, text=f"Calibration status: {status}\nPoints returned: {len(points)} / {len(CALIBRATION_POINTS)}",
        pos=(0, window.size[1] * 0.45), height=20, units="pix",
        color="white" if successful else "yellow", wrapWidth=window.size[0] * 0.95,
        autoLog=False,
    )
    # A failed SDK result may contain samples, an empty tuple, or no point data.
    # Display whatever this attempt returned before allowing an explicit retry.
    if points:
        result_plot = _StimGroup(build_result_plot_stims(window, calibration_result))
    else:
        result_plot = _StimGroup([visual.TextStim(
            window, text="No calibration plot is available for this attempt.",
            height=25, units="pix", color="white", wrapWidth=window.size[0] * 0.8,
            autoLog=False,
        )])

    def draw_review():
        result_plot.draw()
        status_stim.draw()
        prompt.draw()
        window.flip()

    event.clearEvents()
    draw_review()
    selection_stims: list = []
    pending_selection_points = iter(points)
    selection_ready = not successful
    while True:
        keys = event.getKeys(keyList=key_list)
        if not keys:
            if not selection_ready:
                try:
                    selection_stims.extend(
                        build_selection_point_stims(window, next(pending_selection_points))
                    )
                except StopIteration:
                    selection_ready = True
            core.wait(0.005)
            continue
        key = keys[0]
        if key in ("escape", "q"):
            raise UserAbort
        if key == "t" and successful:
            return "accept", set()
        if key == "r":
            return "all", set(range(len(CALIBRATION_POINTS)))
        if key == "v" and successful:
            if not selection_ready:
                for point_result in pending_selection_points:
                    selection_stims.extend(build_selection_point_stims(window, point_result))
                selection_ready = True
            selected = select_points(window, _StimGroup(selection_stims))
            if selected:
                return "selected", selected
            draw_review()
        if key == "c" and successful:
            # Checking is read-only and returns to this same result screen.
            numbered_live_check(window, tracker, latest)
            draw_review()
        if key in ("z", "x") and successful:
            live_check(window, tracker, latest, key)
            draw_review()


def show_status(window: visual.Window, text: str, keys: Sequence[str]) -> str:
    message = visual.TextStim(window, text=text, height=25, units="pix", color="white", wrapWidth=window.size[0] * 0.8)
    message.draw()
    window.flip()
    return event.waitKeys(keyList=list(keys))[0]


def eye_samples_to_cell_array(calibration_points, eye_attribute: str) -> np.ndarray:
    """Create the same sample-by-XY-by-point MATLAB cell-array layout."""
    maximum = max((len(calibration_eye_samples(point, eye_attribute)) for point in calibration_points), default=0)
    output = np.empty((maximum, 2, len(calibration_points)), dtype=object)
    for index in np.ndindex(output.shape):
        output[index] = np.empty((0, 0), dtype=float)
    for point_index, point in enumerate(calibration_points):
        for sample_index, sample in enumerate(calibration_eye_samples(point, eye_attribute)):
            output[sample_index, 0, point_index] = float(sample.position_on_display_area[0])
            output[sample_index, 1, point_index] = float(sample.position_on_display_area[1])
    return output


def safe_participant_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name.strip())
    return cleaned.rstrip(". ")


def save_result(
    participant: str,
    calibration_result,
    output_dir: Path | None = None,
    recording_sink=None,
) -> Path:
    if recording_sink is not None:
        points = []
        for point in calibration_result.calibration_points:
            eyes = {}
            for eye in ("left_eye", "right_eye"):
                eyes[eye] = [{"position": list(sample.position_on_display_area),
                              "validity": str(sample.validity)}
                             for sample in calibration_eye_samples(point, eye)]
            points.append({"target": list(point.position_on_display_area), **eyes})
        recording_sink.append_batch([{"event_type": "calibration", "accepted": True,
                                      "status": str(calibration_result.status), "points": points}])
        return recording_sink.journal_path
    left = eye_samples_to_cell_array(calibration_result.calibration_points, "left_eye")
    right = eye_samples_to_cell_array(calibration_result.calibration_points, "right_eye")
    if output_dir is None:
        output_path = Path.cwd() / f"{safe_participant_name(participant)}_returnedPoints.mat"
    else:
        output_dir = Path(output_dir).expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
        output_path = output_dir / (
            f"{safe_participant_name(participant)}_calibration_{stamp}.mat"
        )
    savemat(
        output_path,
        {
            "pointData": {
                "leftClib": left,  # Original MATLAB field spelling retained.
                "rightCalib": right,
            }
        },
        do_compression=True,
    )
    return output_path


def main(
    participant: str | None = None,
    tracker=None,
    output_dir: Path | None = None,
    keep_window_open: bool = False,
    screen_index: int = 1,
    frequency_hz: float = GAZE_OUTPUT_FREQUENCY_HZ,
    window=None,
    recording_sink=None,
):
    """Run calibration standalone or with a tracker selected by the task."""
    participant = (
        input("Enter the name : ").strip()
        if participant is None else str(participant).strip()
    )
    if not participant or not safe_participant_name(participant):
        raise SystemExit("A valid participant name is required.")

    tracker = find_tracker() if tracker is None else tracker
    configure_frequency(tracker, frequency_hz)
    latest = LatestGaze()
    gaze_callback = latest.callback
    tracker.subscribe_to(tr.EYETRACKER_GAZE_DATA, gaze_callback, as_dictionary=True)
    gaze_subscribed = True

    owns_window = window is None
    calibration = None
    calibration_mode_entered = False
    accepted_result = None
    window_handed_off = False

    try:
        if window is None:
            window = visual.Window(
                fullscr=True,
                screen=int(screen_index),
                units="pix",
                color=BACKGROUND_RGB255,
                colorSpace="rgb255",
                allowGUI=False,
                checkTiming=False,
            )
        event.Mouse(win=window).setVisible(True)
        positioning_guide(window, latest)
        tracker.unsubscribe_from(tr.EYETRACKER_GAZE_DATA, gaze_callback)
        gaze_subscribed = False
        latest.clear()

        calibration = tr.ScreenBasedCalibration(tracker)
        run_responsive_sdk_call(
            window,
            calibration.enter_calibration_mode,
            status_text="Entering calibration mode....",
        )
        calibration_mode_entered = True
        points_to_collect = set(range(len(CALIBRATION_POINTS)))
        target_stims = make_calibration_target_stims(window)
        calculating = visual.TextStim(
            window,
            text="Calculating calibration result....",
            height=20,
            units="pix",
            color=(200, 200, 200),
            colorSpace="rgb255",
            autoLog=False,
        )

        while True:
            collect_points(calibration, window, sorted(points_to_collect), target_stims)
            calculating.draw()
            window.flip()
            wait_with_escape(1.0)
            calibration_result = run_responsive_sdk_call(
                window,
                calibration.compute_and_apply,
                timeout_seconds=30.0,
            )

            # Always review this attempt before deciding whether to collect again.
            action, selected = review_result(window, calibration_result, tracker, latest)
            if action == "accept":
                if calibration_result.status != tr.CALIBRATION_STATUS_SUCCESS:
                    raise RuntimeError("A non-successful calibration cannot be accepted.")
                accepted_result = calibration_result
                break
            if action == "all":
                run_responsive_sdk_call(window, calibration.leave_calibration_mode)
                calibration_mode_entered = False
                run_responsive_sdk_call(window, calibration.enter_calibration_mode)
                calibration_mode_entered = True
                points_to_collect = set(range(len(CALIBRATION_POINTS)))
            else:
                for index in selected:
                    x, y = CALIBRATION_POINTS[index]
                    run_responsive_sdk_call(
                        window,
                        lambda x=x, y=y: calibration.discard_data(x, y),
                    )
                points_to_collect = selected

        run_responsive_sdk_call(
            window,
            calibration.leave_calibration_mode,
            status_text="Calibration accepted. Finalizing tracker calibration....",
        )
        calibration_mode_entered = False
        if recording_sink is None:
            output_path = save_result(participant, accepted_result, output_dir)
        else:
            output_path = save_result(participant, accepted_result, output_dir, recording_sink=recording_sink)
        print(f"Calibration accepted and saved to: {output_path.resolve()}")
        if keep_window_open:
            window_handed_off = True
            return output_path, window
        return output_path

    except SdkCallAbandoned:
        # The SDK has no cancellation primitive. Do not issue a second SDK call
        # concurrently from cleanup; the in-flight daemon call is abandoned.
        calibration_mode_entered = False
        print("Calibration cancelled during a Tobii SDK operation; no result file was saved.")
        return (None, None) if keep_window_open else None
    except SdkCallTimedOut:
        calibration_mode_entered = False
        raise
    except UserAbort:
        print("Calibration cancelled; no result file was saved.")
        return (None, None) if keep_window_open else None
    finally:
        if calibration is not None and calibration_mode_entered:
            try:
                calibration.leave_calibration_mode()
            except Exception as exc:
                print(f"Warning: could not leave calibration mode cleanly: {exc}")
        if gaze_subscribed:
            try:
                tracker.unsubscribe_from(tr.EYETRACKER_GAZE_DATA, gaze_callback)
            except Exception as exc:
                print(f"Warning: could not unsubscribe from gaze data cleanly: {exc}")
        if window is not None and owns_window and not window_handed_off:
            window.close()


# ---------------------------------------------------------------------------
# Stable task-facing API
# ---------------------------------------------------------------------------

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CalibrationConfig:
    screen_index: int = 1
    frequency_hz: float = GAZE_OUTPUT_FREQUENCY_HZ
    keep_window_open: bool = False


@dataclass(frozen=True)
class CalibrationResult:
    accepted: bool
    result_path: Path | None
    window: Any = None


def numbered_live_check(
    window: visual.Window,
    tracker,
    latest: LatestGaze | None = None,
    duration_s: float | None = None,
) -> None:
    """Show all 16 numbered calibration locations with a live gaze cursor.

    This is a read-only verification screen. It does not enter calibration mode,
    call ``compute_and_apply``, discard points, or modify tracker settings.
    Press ``q``/Escape to close; press ``c`` to clear the gaze trail. When
    ``duration_s`` is supplied, the check exits automatically after that time.
    """
    latest = latest or LatestGaze()
    callback = latest.callback
    labels = [
        visual.TextStim(window, text=str(index + 1), pos=normalized_to_pixels(point, window.size),
                        units='pix', height=24, color='yellow', autoLog=False)
        for index, point in enumerate(CALIBRATION_POINTS)
    ]
    cursor = visual.Circle(window, radius=14, units='pix', fillColor=None,
                           lineColor='red', lineWidth=4, autoLog=False)
    tracker.subscribe_to(tr.EYETRACKER_GAZE_DATA, callback, as_dictionary=True)
    started = time.monotonic()
    try:
        event.clearEvents()
        while True:
            sample = latest.get()
            if sample:
                left = sample.get('left_gaze_point_on_display_area')
                right = sample.get('right_gaze_point_on_display_area')
                points = [point for point in (left, right) if usable_point(point)]
                if points:
                    x = float(np.mean([point[0] for point in points])) * window.size[0]
                    y = float(np.mean([point[1] for point in points])) * window.size[1]
                    cursor.pos = (x - window.size[0] / 2.0, window.size[1] / 2.0 - y)
                    cursor.draw()
            # Draw labels only. A target circle behind each label made the
            # two-digit numbers difficult to read on the check screen.
            for label in labels:
                label.draw()
            visual.TextStim(window, text='Calibration check: numbered targets | C=clear | Q=quit',
                            pos=(0, -window.size[1] * 0.46), units='pix', height=18,
                            color='white', autoLog=False).draw()
            window.flip()
            keys = event.getKeys(keyList=['c', 'q', 'escape'])
            if 'c' in keys:
                latest.clear()
            if 'q' in keys or 'escape' in keys:
                return
            if duration_s is not None and time.monotonic() - started >= float(duration_s):
                return
            core.wait(0.01)
    finally:
        tracker.unsubscribe_from(tr.EYETRACKER_GAZE_DATA, callback)
        latest.clear()


def calibration_check(window, tracker, latest_gaze=None, duration_s: float | None = None) -> None:
    """Public alias for the non-destructive numbered calibration check."""
    return numbered_live_check(window, tracker, latest_gaze, duration_s)


def draw_result_plot(window: visual.Window, calibration_result, selected: set[int] | None = None) -> None:
    """Backward-compatible immediate-draw wrapper from the original script."""
    for stim in build_result_plot_stims(window, calibration_result, selected):
        stim.draw()


def draw_selection_plot(window: visual.Window, calibration_result, selected: set[int]) -> None:
    """Backward-compatible immediate-draw wrapper from the original script."""
    for stim in build_selection_plot_stims(window, calibration_result):
        stim.draw()
    for index, point in enumerate(CALIBRATION_POINTS):
        marker = visual.Circle(
            window, radius=15, pos=normalized_to_pixels(point, window.size), units='pix',
            fillColor='red' if index in selected else 'yellow', lineColor=None, autoLog=False,
        )
        marker.draw()


def calibrate_tobii(
    tracker: Any,
    participant_id: str,
    output_dir: Path,
    config: CalibrationConfig | None = None,
    window: Any = None,
    recording_sink=None,
) -> CalibrationResult:
    """Run the complete original 16-point TX300 calibration workflow."""
    config = config or CalibrationConfig()
    value = main(
        participant=str(participant_id), tracker=tracker, output_dir=Path(output_dir),
        keep_window_open=config.keep_window_open, screen_index=config.screen_index,
        frequency_hz=config.frequency_hz, window=window, recording_sink=recording_sink,
    )
    if config.keep_window_open:
        result_path, returned_window = value
        return CalibrationResult(result_path is not None, result_path, returned_window)
    return CalibrationResult(value is not None, value, window)


def measure_eye_distance_cm(tracker, duration_s: float = 3.0, default_cm: float = 57.0) -> float:
    """Measure the phase-2 script's mean Z distance without changing calibration."""
    values: list[float] = []
    callback = None
    try:
        callback = lambda data: values.extend(
            float(data[key][2]) / 10.0
            for key in ('left_gaze_origin_in_user_coordinate_system', 'right_gaze_origin_in_user_coordinate_system')
            if data.get(key) is not None and len(data[key]) >= 3
        )
        tracker.subscribe_to(tr.EYETRACKER_GAZE_DATA, callback, as_dictionary=True)
        time.sleep(max(0.0, float(duration_s)))
    finally:
        if callback is not None:
            try:
                tracker.unsubscribe_from(tr.EYETRACKER_GAZE_DATA, callback)
            except Exception:
                pass
    return sum(values) / len(values) if values else float(default_cm)


def calibrate_with_titta_9_point(
    tracker,
    participant_id: str,
    output_dir: Path,
    *,
    screen_size: tuple[int, int] = (1920, 1080),
    sampling_rate: int = 250,
    monitor_name: str = 'testMonitor',
):
    """Optional compatibility path for the standalone phase2 Titta script.

    The normal public path is :func:`calibrate_tobii` (the original 16-point
    SDK workflow). This helper preserves the separate 9-point Titta workflow
    for tasks that explicitly used ``phase2_calibrate.py``.
    """
    from psychopy import monitors, visual
    from titta import Titta
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    distance_cm = measure_eye_distance_cm(tracker)
    monitor = monitors.Monitor(monitor_name)
    monitor.setSizePix(list(screen_size))
    monitor.setWidth(53)
    monitor.setDistance(distance_cm)
    owned_window = visual.Window(size=list(screen_size), fullscr=True, monitor=monitor,
                                 color='white', colorSpace='rgb', units='pix')
    settings = Titta.get_defaults(tracker.model)
    settings.SAMPLING_RATE = int(sampling_rate)
    settings.N_CAL_TARGETS = 9
    settings.DATA_STORAGE_PATH = str(output_dir)
    settings.FILENAME = f'participant_{participant_id}'
    targets = ((0, (0.15, 0.10)), (1, (0.15, 0.50)), (2, (0.15, 0.90)),
               (5, (0.50, 0.10)), (6, (0.50, 0.50)), (7, (0.50, 0.90)),
               (10, (0.85, 0.10)), (11, (0.85, 0.50)), (12, (0.85, 0.90)))
    for index, target in targets:
        settings.CAL_TARGETS[index] = list(target)
    titta_tracker = Titta.Connect(settings)
    titta_tracker.init()
    try:
        titta_tracker.calibrate(owned_window)
        titta_tracker.save_data(append_version=False)
    finally:
        try:
            owned_window.close()
        except Exception:
            pass
    return titta_tracker


if __name__ == "__main__":
    main()
