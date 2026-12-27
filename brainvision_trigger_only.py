# brainvision_trigger_only.py
# Clean BrainVision-only module
# Contains only Recorder connection, timing anchor and marker sending.
# No participant dialog, no task execution, no pandas, no CSV logging.

import ctypes
import csv
import os
import time
from ctypes import wintypes
from pathlib import Path
from psychopy import core


WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
MAPVK_VK_TO_VSC = 0

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


brainvision_target_hwnd = None
triggerTimingLog = []
stimulusClock = core.Clock()

_anchor_perf_ns = None
_anchor_wall_ns = None


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


user32.PostMessageW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetGUIThreadInfo.argtypes = [
    wintypes.DWORD, ctypes.POINTER(GUITHREADINFO),
]
user32.GetGUIThreadInfo.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [
    wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL


def _window_title(hwnd):
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""

    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _process_exe_name(pid):
    handle = kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION, False, pid,
    )
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(
            handle, 0, buf, ctypes.byref(size),
        ):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)



def find_brainvision_window():

    matches = []
    fallback = []

    EnumWindowsProc = ctypes.WINFUNCTYPE(
        ctypes.c_bool,
        wintypes.HWND,
        wintypes.LPARAM
    )


    def enum_callback(hwnd, lParam):

        if not user32.IsWindowVisible(hwnd):
            return True

        title = _window_title(hwnd)
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe_name = _process_exe_name(pid.value)

        if exe_name.lower() == "recorder.exe":
            matches.append((hwnd, title))
        elif title.strip().lower() == "recorder":
            fallback.append((hwnd, title))

        return True


    callback = EnumWindowsProc(enum_callback)
    user32.EnumWindows(callback, 0)


    candidates = matches if matches else fallback
    if not candidates:
        raise RuntimeError(
            "BrainVision Recorder was not found. Open Recorder before starting the task."
        )

    candidates.sort(key=lambda item: (
        item[1].strip().lower() != "recorder", item[1].lower(),
    ))
    return candidates[0]



def get_brainvision_key_target(recorder_hwnd):

    global brainvision_target_hwnd

    process_id = wintypes.DWORD()

    thread_id = user32.GetWindowThreadProcessId(
        recorder_hwnd,
        ctypes.byref(process_id)
    )


    gui = GUITHREADINFO()
    gui.cbSize = ctypes.sizeof(GUITHREADINFO)


    if thread_id and user32.GetGUIThreadInfo(
        thread_id,
        ctypes.byref(gui)
    ):

        if gui.hwndFocus:
            brainvision_target_hwnd = gui.hwndFocus
            return gui.hwndFocus

        if gui.hwndActive:
            brainvision_target_hwnd = gui.hwndActive
            return gui.hwndActive


    brainvision_target_hwnd = recorder_hwnd
    return recorder_hwnd



def initializeTimingAnchor():

    global _anchor_perf_ns, _anchor_wall_ns

    wall_before = time.time_ns()
    perf = time.perf_counter_ns()
    wall_after = time.time_ns()

    _anchor_perf_ns = perf
    _anchor_wall_ns = (
        wall_before + wall_after
    ) // 2



def pressKeyToBrainVision(currKey):

    if brainvision_target_hwnd is None:
        return False, 0, 0, 0


    scan_code = user32.MapVirtualKeyW(
        currKey,
        MAPVK_VK_TO_VSC
    )


    lparam_down = 1 | (scan_code << 16)
    lparam_up = (
        1 |
        (scan_code << 16) |
        (1 << 30) |
        (1 << 31)
    )


    if 0x60 <= currKey <= 0x69:
        char_code = ord(
            str(currKey - 0x60)
        )
    else:
        char_code = 0



    ctypes.set_last_error(0)
    ok_down = user32.PostMessageW(
        brainvision_target_hwnd,
        WM_KEYDOWN,
        currKey,
        lparam_down
    )


    err_down = ctypes.get_last_error() if not ok_down else 0
    err_char = 0
    if char_code:
        ctypes.set_last_error(0)
        ok_char = user32.PostMessageW(
            brainvision_target_hwnd,
            WM_CHAR,
            char_code,
            lparam_down
        )
        err_char = ctypes.get_last_error() if not ok_char else 0
    else:
        ok_char = True


    ctypes.set_last_error(0)
    ok_up = user32.PostMessageW(
        brainvision_target_hwnd,
        WM_KEYUP,
        currKey,
        lparam_up
    )


    err_up = ctypes.get_last_error() if not ok_up else 0
    return bool(ok_down and ok_char and ok_up), err_down, err_char, err_up



def sendTrigger(trigger):

    return pressKeyToBrainVision(trigger)


def _flipTimestampAndSend(event_label, trial_index, picture, trigger,
                           reset_stimulus_clock=False):
    flip_perf_ns = time.perf_counter_ns()
    flip_wall_ns = time.time_ns()
    if reset_stimulus_clock:
        stimulusClock.reset()
    post_begin_ns = time.perf_counter_ns()
    ok, err_down, err_char, err_up = pressKeyToBrainVision(trigger)
    post_end_ns = time.perf_counter_ns()
    triggerTimingLog.append({
        'trial_index': int(trial_index), 'picture': str(picture),
        'event': str(event_label),
        'numpad_key': int(trigger - 0x60) if 0x60 <= trigger <= 0x69 else int(trigger),
        'flip_perf_counter_ns': int(flip_perf_ns),
        'flip_wall_time_ns': int(flip_wall_ns),
        'postmessage_begin_perf_ns': int(post_begin_ns),
        'postmessage_end_perf_ns': int(post_end_ns),
        'postmessage_duration_ms': (post_end_ns - post_begin_ns) / 1e6,
        'postmessage_ok': bool(ok), 'postmessage_error_down': int(err_down),
        'postmessage_error_char': int(err_char), 'postmessage_error_up': int(err_up),
        'psychopy_flip_return_s': None,
    })


def sendTriggerOnFlip(window, trigger, event_label, trial_index, picture,
                      reset_stimulus_clock=False):
    window.callOnFlip(
        _flipTimestampAndSend, event_label, trial_index, picture, trigger,
        reset_stimulus_clock,
    )


def attachFlipReturn(event_label, trial_index, flip_return):
    if triggerTimingLog:
        row = triggerTimingLog[-1]
        if row['event'] == event_label and row['trial_index'] == int(trial_index):
            row['psychopy_flip_return_s'] = (
                None if flip_return is None else float(flip_return)
            )


def saveTriggerTimingLog(path):
    """Persist every attempted flip-synchronised marker for later QA."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not triggerTimingLog:
        return 0
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(triggerTimingLog[0]))
        writer.writeheader()
        writer.writerows(triggerTimingLog)
    return len(triggerTimingLog)
