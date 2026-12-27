"""Exercise calibration review without loading PsychoPy or a live tracker."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


class UserAbort(Exception):
    pass


class SdkCallAbandoned(UserAbort):
    pass


class SdkCallTimedOut(RuntimeError):
    pass


@pytest.fixture
def calibration_source():
    path = ROOT / "tobii_calibration.py"
    return ast.parse(path.read_text(encoding="utf-8")), str(path)


def calibration_harness(calibration_source, statuses, keys, with_samples=False):
    tree, filename = calibration_source
    state = SimpleNamespace(
        collections=[], compute=0, enter=0, leave=0, retries=0, saved=[], discarded=[],
        text_draws=[], plots=[], selections=0, checks=0, image_checks=[], flips=0, polls=0,
    )
    status_iterator = iter(statuses)
    key_iterator = iter(keys)
    points = tuple((index % 4 / 3, index // 4 / 3) for index in range(16))

    class Stimulus:
        def __init__(self, *args, **kwargs):
            self.__dict__.update(kwargs)

        def draw(self):
            if hasattr(self, "text"):
                state.text_draws.append(self.text)

    class Calibration:
        def enter_calibration_mode(self):
            if state.enter:
                assert state.retries >= state.enter, "A full retry started without an operator request"
            state.enter += 1

        def leave_calibration_mode(self):
            state.leave += 1

        def compute_and_apply(self):
            state.compute += 1
            status = next(status_iterator)
            if with_samples:
                sample = SimpleNamespace(validity="used", position_on_display_area=(0.31, 0.42))
                returned_points = (SimpleNamespace(position_on_display_area=(0.3, 0.4),
                                                   left_eye=(sample,), right_eye=()),)
            else:
                # Cover both ways an unsuccessful SDK result may omit data.
                returned_points = None if status == "failure" else ()
            return SimpleNamespace(status=status, calibration_points=returned_points)

        def discard_data(self, x, y):
            state.discarded.append((x, y))

    calibration = Calibration()
    tracker = SimpleNamespace(subscribe_to=lambda *args, **kwargs: None,
                              unsubscribe_from=lambda *args, **kwargs: None)

    def flip():
        state.flips += 1

    window = SimpleNamespace(size=(1920, 1080), flip=flip)

    def get_keys(keyList):
        state.polls += 1
        if state.polls > 30:
            raise AssertionError("The review did not respond to the scripted operator input")
        key = next(key_iterator)
        if key is None or key not in keyList:
            return []
        if key == "r":
            state.retries += 1
        return [key]

    def save_result(participant, result, output_dir):
        assert result.status == "success"
        state.saved.append(result)
        return Path("simulated_result_not_written.mat")

    def collect_points(calibration, window, indices, target_stims):
        state.collections.append(list(indices))

    def select_points(*args):
        state.selections += 1
        return {2, 5}

    def check(*args):
        state.checks += 1

    namespace = {
        "GAZE_OUTPUT_FREQUENCY_HZ": 250.0, "CALIBRATION_POINTS": points,
        "UserAbort": UserAbort, "SdkCallAbandoned": SdkCallAbandoned,
        "SdkCallTimedOut": SdkCallTimedOut,
        "safe_participant_name": lambda value: value,
        "configure_frequency": lambda *args: None,
        "LatestGaze": lambda: SimpleNamespace(callback=lambda *args: None, clear=lambda: None),
        "tr": SimpleNamespace(EYETRACKER_GAZE_DATA="gaze", CALIBRATION_STATUS_SUCCESS="success",
                              VALIDITY_VALID_AND_USED="used", ScreenBasedCalibration=lambda tracker: calibration),
        "visual": SimpleNamespace(TextStim=Stimulus, Circle=Stimulus, Line=Stimulus),
        "event": SimpleNamespace(Mouse=lambda **kwargs: SimpleNamespace(setVisible=lambda value: None),
                                 clearEvents=lambda: None, getKeys=get_keys),
        "core": SimpleNamespace(wait=lambda seconds: None),
        "positioning_guide": lambda *args: None,
        "run_responsive_sdk_call": lambda window, operation, **kwargs: operation(),
        "make_calibration_target_stims": lambda window: (),
        "collect_points": collect_points, "wait_with_escape": lambda seconds: None,
        "save_result": save_result, "select_points": select_points,
        "numbered_live_check": check,
        "live_check": lambda window, tracker, latest, key: state.image_checks.append(key),
    }
    names = {
        "main", "review_result", "_StimGroup", "build_result_plot_stims",
        "build_selection_point_stims", "calibration_eye_samples", "calibration_sample_is_used",
        "normalized_to_pixels",
    }
    definitions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                              *definitions], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, filename, "exec"), namespace)
    actual_plot_builder = namespace["build_result_plot_stims"]

    def track_plot(window, result, selected=None):
        state.plots.append(result.status)
        return actual_plot_builder(window, result, selected)

    namespace["build_result_plot_stims"] = track_plot
    state.run = lambda: namespace["main"](participant="audit", tracker=tracker, window=window)
    return namespace, state


@pytest.mark.parametrize("status", ["failure", "success_left_eye", "success_right_eye"])
def test_non_success_waits_for_operator_and_cannot_be_accepted(calibration_source, status):
    namespace, state = calibration_harness(calibration_source, [status], [None, "t", "c", "v", "z", None, "q"])
    assert state.run() is None
    assert state.compute == 1
    assert state.collections == [list(range(16))]
    assert state.enter == state.leave == 1
    assert not state.saved and not state.retries
    assert not state.checks and not state.selections and not state.image_checks
    assert any(f"Calibration status: {status}" in message for message in state.text_draws)
    assert "No calibration plot is available for this attempt." in state.text_draws


def test_failure_shows_available_plot_before_explicit_retry(calibration_source):
    namespace, state = calibration_harness(calibration_source, ["failure", "success"], [None, "r", "t"], with_samples=True)
    assert state.run() is not None
    assert state.collections == [list(range(16)), list(range(16))]
    assert state.plots == ["failure", "success"]
    assert state.compute == state.enter == state.leave == 2
    assert state.retries == len(state.saved) == 1


def test_successful_result_still_requires_accept_or_explicit_retry(calibration_source):
    namespace, state = calibration_harness(calibration_source, ["success", "success"], [None, "r", None, "t"], with_samples=True)
    assert state.run() is not None
    assert state.compute == 2 and state.retries == 1
    assert state.collections == [list(range(16)), list(range(16))]
    assert len(state.saved) == 1


def test_selected_point_retry_is_preserved(calibration_source):
    namespace, state = calibration_harness(calibration_source, ["success", "success"], ["v", "t"], with_samples=True)
    assert state.run() is not None
    assert state.collections == [list(range(16)), [2, 5]]
    assert state.compute == 2 and state.enter == state.leave == 1
    assert state.discarded == [namespace["CALIBRATION_POINTS"][i] for i in (2, 5)]


def test_live_checks_return_to_same_successful_result(calibration_source):
    namespace, state = calibration_harness(calibration_source, ["success"], ["c", "z", "x", "t"], with_samples=True)
    assert state.run() is not None
    assert state.compute == 1 and state.checks == 1
    assert state.image_checks == ["z", "x"]
    assert sum("Calibration status: success" in message for message in state.text_draws) == 4


def test_main_rejects_invalid_acceptance_of_failed_result(calibration_source):
    namespace, state = calibration_harness(calibration_source, ["failure"], [])
    namespace["review_result"] = lambda *args: ("accept", set())
    with pytest.raises(RuntimeError, match="non-successful calibration cannot be accepted"):
        state.run()
    assert state.compute == 1 and not state.saved
