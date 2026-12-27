# main_task_part1.py
# Device integration layer
# Device selection and recording for the experimental task.

import importlib.util
import atexit
import sys
from datetime import datetime
from pathlib import Path

brainvision_target = None
tobii_session = None
device_metadata = {}
session_finalizer = None
session_store = None


def load_module(filename, module_name):
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(module_name, path)

    if spec is None or spec.loader is None:
        raise ImportError(filename)

    module = importlib.util.module_from_spec(spec)
    # Some libraries (notably dataclasses) resolve the module through
    # sys.modules while executing decorators. Register it before exec_module.
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


# =====================================================
# BrainVision
# =====================================================

try:
    bv = load_module(
        "brainvision_trigger_only.py",
        "brainvision_trigger_only"
    )

    find_brainvision_window = bv.find_brainvision_window
    get_brainvision_key_target = bv.get_brainvision_key_target
    initializeTimingAnchor = bv.initializeTimingAnchor
    pressKeyToBrainVision = bv.pressKeyToBrainVision
    sendTriggerOnFlip = bv.sendTriggerOnFlip
    attachFlipReturn = bv.attachFlipReturn
    stimulusClock = bv.stimulusClock

    brainvision_enabled = True

except Exception as e:
    print("BrainVision load error:", e)
    brainvision_enabled = False

    def attachFlipReturn(*args):
        return None


def connect_brainvision():

    global brainvision_target

    if not brainvision_enabled:
        print("BrainVision disabled")
        return False

    try:
        hwnd, _ = find_brainvision_window()

        brainvision_target = (
            get_brainvision_key_target(hwnd)
        )

        initializeTimingAnchor()

        print("BrainVision connected")
        return True

    except Exception as e:
        print("BrainVision connection error:", e)
        brainvision_target = None
        return False



def send_marker(code):

    if brainvision_target is None:
        return

    try:
        pressKeyToBrainVision(code)

    except Exception as e:
        print("Marker error:", e)



# =====================================================
# Tobii
# =====================================================

try:
    from tobii_selector import choose_eye_tracker
except Exception as e:
    raise RuntimeError("The eye-tracker selector could not be loaded.") from e


def select_tobii_before_window():
    """Complete tracker discovery before opening the PsychoPy task window."""
    try:
        from tobii_tracker import load_tobii_research
        tr = load_tobii_research()
        sdk_error = None
    except Exception as exc:
        tr = None
        sdk_error = exc
        print("Tobii SDK unavailable:", exc)

    selected_tracker = choose_eye_tracker(tr, initial_error=sdk_error)
    if selected_tracker is None:
        print("Operator chose to continue without eye tracking")
    return selected_tracker



def connect_tobii(
        participant_id,
        win,
        data_folder,
        selected_tracker,
        session_id=None,
):

    global tobii_session, device_metadata

    try:
        from tobii_tracker import TobiiTracker

        # Load calibration only after tracker discovery/selection. A missing
        # calibration dependency must not suppress the selector itself.
        calibration_module = load_module(
            "tobii_calibration.py", "tobii_calibration_module"
        )
        calibrate_tobii = calibration_module.calibrate_tobii

        output_dir = Path(data_folder)
        output_dir.mkdir(parents=True, exist_ok=True)
        if session_store is None:
            raise RuntimeError("The session recording must be created before connecting devices")
        raw_file = session_store.journal_path

        diag_file = raw_file


        tobii_session = TobiiTracker(
            raw_file,
            diag_file,
            tracker=selected_tracker,
            recording=session_store.recording,
        )

        # Verify that the selected device is actually streaming before
        # entering the longer calibration workflow.
        precheck_result = tobii_session.precheck()


        calibration_result = calibrate_tobii(
            tobii_session.tracker,
            participant_id,
            output_dir,
            window=win,
            recording_sink=session_store,
        )

        if not calibration_result.accepted:
            raise RuntimeError("Tobii calibration was cancelled or not accepted.")

        try:
            tobii_session.metadata["gaze_output_frequency_hz"] = float(
                tobii_session.tracker.get_gaze_output_frequency()
            )
        except Exception:
            pass


        tobii_session.start()

        device_metadata.update({
            "tracker": tobii_session.metadata,
            "precheck": precheck_result,
            "calibration_accepted": True,
            "recording_start_system_us": tobii_session.recording_start_system_us,
            "recording_start_wall_iso": tobii_session.recording_start_wall_iso,
        })
        _save_device_metadata()

        print("Tobii recording started")


    except Exception as e:

        print(
            "Tobii initialization failed:",
            e
        )

        if tobii_session is not None:
            try:
                tobii_session.stop()
            except Exception as stop_error:
                print("Tobii cleanup error:", stop_error)
        tobii_session = None
        raise RuntimeError("The selected eye tracker could not be initialized.") from e


def ask_continue_without_brainvision(win):
    """Ask whether the operator wants to run the task without EEG triggers."""
    from psychopy import visual, event

    prompt = visual.TextStim(
        win,
        text=(
            "BrainVision Recorder was not found.\n\n"
            "Do you want to continue without BrainVision triggers?\n\n"
            "Press Y for Yes or N for No."
        ),
        color="white",
        height=30,
        wrapWidth=win.size[0] * 0.8,
        units="pix",
        autoLog=False,
    )
    event.clearEvents()
    while True:
        prompt.draw()
        win.flip()
        keys = event.waitKeys(keyList=["y", "n", "escape"])
        if "y" in keys:
            return True
        if "n" in keys or "escape" in keys:
            return False


def send_marker_on_flip(win, code, event_label, trial_index, picture,
                        reset_stimulus_clock=False):
    if brainvision_target is None:
        return False
    sendTriggerOnFlip(
        win, code, event_label, trial_index, picture,
        reset_stimulus_clock,
    )
    return True


def get_trigger_result(event_label, trial_index, picture):
    if brainvision_enabled and bv.triggerTimingLog:
        row = bv.triggerTimingLog[-1]
        if (row["event"], row["trial_index"], row["picture"]) == (event_label, trial_index, picture):
            return dict(row)
    return None


def get_device_metadata():
    return dict(device_metadata)


def register_session_finalizer(callback):
    global session_finalizer
    session_finalizer = callback


def finish_registered_session(status, reason):
    if session_finalizer is not None:
        session_finalizer(status, reason)


def tobii_system_time_us():
    """Return the Tobii/host synchronization timestamp while connected."""
    if tobii_session is None:
        return None
    try:
        return int(tobii_session.tr.get_system_time_stamp())
    except Exception:
        return None



def initialize_devices(
        participant_id,
        win,
        data_folder,
        selected_tracker,
        session_id=None,
        store=None,
):

    global device_metadata, session_store

    file_stem = session_id or participant_id
    output_dir = Path(data_folder)
    output_dir.mkdir(parents=True, exist_ok=True)
    session_store = store
    if session_store is None:
        raise RuntimeError("A shared session store is required")
    device_metadata = {
        "participant_id": participant_id,
        "session_id": file_stem,
        "saved_at": datetime.now().astimezone().isoformat(),
        "eye_tracker_status": "not_selected" if selected_tracker is None else "selected",
    }

    brainvision_connected = connect_brainvision()
    device_metadata["brainvision_connected"] = brainvision_connected
    if not brainvision_connected:
        if not ask_continue_without_brainvision(win):
            _save_device_metadata()
            raise RuntimeError("The operator chose not to continue without BrainVision.")

    if selected_tracker is None:
        device_metadata["eye_tracker_status"] = "continued_without_tracker"
        _save_device_metadata()
        return

    connect_tobii(participant_id, win, output_dir, selected_tracker,
                  session_id=session_id)
    device_metadata["eye_tracker_status"] = "recording"
    _save_device_metadata()


def _save_device_metadata():
    if session_store is None or session_store.recording.closed:
        return
    import copy
    previous = session_store.devices
    delta = {key: copy.deepcopy(value) for key, value in device_metadata.items()
             if key not in previous or previous[key] != value}
    if delta:
        session_store.append_batch([{"event_type": "device_metadata", "devices": delta}])



def stop_devices():

    global tobii_session

    if tobii_session is not None:

        try:
            tobii_session.stop()
            device_metadata["recording_stop_wall_iso"] = datetime.now().astimezone().isoformat()
            device_metadata["recording_stop_system_us"] = int(tobii_session.tr.get_system_time_stamp())
            device_metadata["final_stats"] = tobii_session.stats()
            device_metadata["final_stats"].pop("tracker", None)
            stats = device_metadata["final_stats"]["recording"]
            stats["written_samples_at_device_stop"] = stats.pop("written_samples")
            device_metadata["eye_tracker_status"] = "stopped"
            _save_device_metadata()
            print("Tobii stopped")

        except Exception as e:
            print("Tobii stop error:", e)
            device_metadata["eye_tracker_status"] = "stop_failed"
            device_metadata["device_shutdown_error"] = str(e)
            _save_device_metadata()
            raise RuntimeError("The eye tracker could not be stopped cleanly") from e

        finally:
            tobii_session = None

    # Full trigger results are queued by the task immediately after each flip.


# Also protect direct execution of main_task_part2.py and interpreter shutdown.
atexit.register(stop_devices)
