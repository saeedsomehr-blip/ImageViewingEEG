
from psychopy import visual, core, event, gui
import atexit
import copy
import importlib.metadata
import os
import random
import re
import time
from datetime import datetime
import ctypes
from pathlib import Path

from task_storage import SessionStore, PrimaryLogError, export_eye_workbook
from PIL import Image

import arabic_reshaper
from bidi.algorithm import get_display


# External device integration
from main_task_part1 import (
    initialize_devices, select_tobii_before_window,
    send_marker_on_flip, attachFlipReturn,
    stop_devices, tobii_system_time_us, get_trigger_result,
    register_session_finalizer, get_device_metadata,
)



# =====================================================
# Persian text correction
# =====================================================

def fix_persian_text(text):

    reshaped = arabic_reshaper.reshape(text)

    return get_display(reshaped)



# =====================================================
# SETTINGS
# =====================================================

IMAGE_DURATION = 12

FIXATION_DURATION = 2

SECTION3_FIXATION_DURATION = 5

BLACK_SCREEN_DURATION = 0.02

RESPONSE_HIT_RADIUS = 48

FULLSCREEN = os.environ.get("TEST4_FULLSCREEN", "0").lower() in ("1", "true", "yes")
stimulusClock = core.Clock()


BASE_DIR = Path(__file__).resolve().parent

SECTION1_FOLDER = str(BASE_DIR / "S01")

SECTION2_FOLDER = str(BASE_DIR / "S02")

SECTION3_FOLDER = str(BASE_DIR / "S03")

SECTION_FOLDERS = {
    "Section1": SECTION1_FOLDER,
    "Section2": SECTION2_FOLDER,
    "Section3": SECTION3_FOLDER,
}

DATA_FOLDER = str(BASE_DIR / "data")



# =====================================================
# PARTICIPANT ID
# =====================================================

info = {

    "Participant ID": ""

}



dlg = gui.DlgFromDict(

    info,

    title="Participant ID"

)



if not dlg.OK:

    core.quit()



participant_id = info["Participant ID"].strip()

if not participant_id:
    raise RuntimeError("Participant ID is required.")
if re.search(r'[<>:"/\\|?*\x00-\x1f]', participant_id):
    raise RuntimeError("Participant ID contains characters that are invalid in filenames.")

SESSION_STAMP = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
SESSION_ID = f"{participant_id}_{SESSION_STAMP}"

# The Tk selector must close before PsychoPy creates its black task window.
selected_eye_tracker = select_tobii_before_window()





# =====================================================
# SCREEN SIZE 99%
# =====================================================

user32 = ctypes.windll.user32


screen_width = user32.GetSystemMetrics(0)

screen_height = user32.GetSystemMetrics(1)



WINDOW_WIDTH = screen_width if FULLSCREEN else int(screen_width * 0.99)

WINDOW_HEIGHT = screen_height if FULLSCREEN else int(screen_height * 0.99)



POS_X = int((screen_width - WINDOW_WIDTH) / 2)

POS_Y = int((screen_height - WINDOW_HEIGHT) / 2)






# =====================================================
# WINDOW
# =====================================================

win = visual.Window(

    size=(WINDOW_WIDTH, WINDOW_HEIGHT),

    pos=(POS_X, POS_Y),

    fullscr=FULLSCREEN,

    allowGUI=False,

    color="black",

    units="pix"

)





# One permanent recording starts before devices/calibration; there are no
# per-device output files. Eye Excel is built by an independent process;
# the small task workbook is exported after acquisition stops.
excel_file = os.path.join(DATA_FOLDER, SESSION_ID + "_task.xlsx")
task_event_file = os.path.join(DATA_FOLDER, SESSION_ID + "_recording.jsonl")
try:
    store = SessionStore(task_event_file, excel_file)
except Exception:
    win.close()
    raise
session_started_at = datetime.now().astimezone().isoformat()

# BrainVision confirmation and selected-trackers' calibration use this window.
try:
    store.append_batch([{"event_type": "session_snapshot", "session": {
        "participant_id": participant_id, "session_id": SESSION_ID, "status": "running",
        "started_at": session_started_at, "screen_size_px": [screen_width, screen_height],
        "journal_schema_version": 3,
    }}])
    initialize_devices(participant_id, win, DATA_FOLDER, selected_eye_tracker,
                       session_id=SESSION_ID, store=store)
except Exception as exc:
    try:
        stop_devices()
        store.append_batch([{"event_type": "session_snapshot", "session": {
            "participant_id": participant_id, "session_id": SESSION_ID,
            "status": "failed", "reason": str(exc),
            "screen_size_px": [screen_width, screen_height],
            "devices_at_end": get_device_metadata(),
        }}])
    finally:
        win.close()
        store.close()
        store.export()
    raise


# =====================================================
# FONT
# =====================================================

FONT_NAME = "B Nazanin Bold"





# =====================================================
# TEXT OBJECT
# =====================================================

text = visual.TextStim(

    win,

    text="",

    color="white",

    font=FONT_NAME,

    height=40,

    wrapWidth=1200

)






# =====================================================
# IMAGE OBJECT
# =====================================================

image_stim = visual.ImageStim(

    win,

    size=(900,900)

)






# =====================================================
# QUESTIONS
# =====================================================

QUESTION_PAGE_1 = [

    "این تصویر چقدر برای شما جذاب و لذت بخش بود؟",

    "رنگ ها در تصویر چقدر برای شما خوشایند بود؟",

    "به نظر شما این تصویر چقدر پیچیده و مبهم بود؟"

]





QUESTION_PAGE_2_TITLE = (

    "کدام بخش تصویر بیشتر توجه شما را جلب کرد؟"

)





QUESTION_PAGE_2 = [

    "چهره ها و پیکره های انسانی",

    "حیوانات و فضای طبیعی",

    "معماری ساختمان ها",

    "نقوش تزئینی، فرش و پس زمینه",

    "متن (نوشته هایی که در تصویر بود)",

    "کل فضای تصویر به صورت یکپارچه"

]






# =====================================================
# CREATE EXCEL
# =====================================================

section_excel_files = {name: excel_file for name in SECTION_FOLDERS}
pending_task_events = []
current_trial = None
active_image = None
active_fixation = None
session_finalized = False
storage_warning = None
primary_error_displayed = False
session_metadata = {
    "participant_id": participant_id, "session_id": SESSION_ID,
    "status": "running", "reason": None,
    "started_at": session_started_at,
    "screen_size_px": [screen_width, screen_height],
    "window_size_px": [WINDOW_WIDTH, WINDOW_HEIGHT], "fullscreen": FULLSCREEN,
    "image_duration_s": IMAGE_DURATION, "fixation_duration_s": FIXATION_DURATION,
    "section3_fixation_duration_s": SECTION3_FIXATION_DURATION,
    "clock_reference": "perf_counter_ns for elapsed time; wall_time_ns for UTC epoch; flip_s uses PsychoPy's window clock",
    "timing_scope": "Software flip timestamps; physical onset and Recorder reception are not measured",
    "task_version": "TEST4-2026-11-03-live-eye-export-v4",
    "journal_schema_version": 3,
}
store.append_batch([{"event_type": "device_metadata", "devices": get_device_metadata()}])
try:
    session_metadata["psychopy_version"] = importlib.metadata.version("psychopy")
except importlib.metadata.PackageNotFoundError:
    session_metadata["psychopy_version"] = "unknown"


def capture_task_event(event_type, **fields):
    record = {
        "event_type": event_type, "session_id": SESSION_ID,
        "participant_id": participant_id,
        "wall_time_ns": time.time_ns(), "perf_counter_ns": time.perf_counter_ns(),
        "tobii_system_time_us": tobii_system_time_us(), **copy.deepcopy(fields),
    }
    pending_task_events.append(record)
    return record


def flush_task_events():
    global primary_error_displayed
    try:
        store.recording.check_health()
        if pending_task_events:
            store.append_batch(pending_task_events)
            pending_task_events.clear()
    except PrimaryLogError:
        if not primary_error_displayed:
            primary_error_displayed = True
            error = visual.TextStim(
                win, text="Primary data logging failed. The experiment has stopped.\n\n"
                "Check the disk and output folder. Press Escape to close.",
                color="white", height=30, wrapWidth=win.size[0] * 0.85,
            )
            image_to_finish = active_image
            offset = queue_flip_event("image_offset", **trial_context(image_to_finish)) if image_to_finish else None
            error.draw()
            win.flip()
            if image_to_finish is not None:
                finish_image(offset, image_to_finish)
            event.waitKeys(keyList=["escape"])
        raise


def capture_flip_event(target, event_type, fields):
    target.update(capture_task_event(event_type, flip_time_s=target.get("flip_time_s"), **fields))


def queue_flip_event(event_type, **fields):
    stamp = {}
    win.timeOnFlip(stamp, "flip_time_s")
    win.callOnFlip(capture_flip_event, stamp, event_type, fields)
    return stamp


def trial_context(trial):
    return {key: trial[key] for key in
            ("trial_uid", "section", "trial_number", "image_id", "image_order", "eeg_trigger_key")}


def save_trial(trial):
    capture_task_event("trial_snapshot", trial=trial)


def save_excel(rows):
    # Update the durable recording asynchronously; no Excel work during trials.
    if isinstance(rows, dict):
        rows = [rows]
    if rows:
        capture_task_event("rows_snapshot", rows=rows)
        flush_task_events()


def export_excel():
    global storage_warning
    if store.export():
        storage_warning = None
        print("Task data saved:", excel_file)
    else:
        storage_warning = "Excel export failed; rebuild it from the permanent recording."
        print(storage_warning, store.export_error, task_event_file)


def finish_fixation():
    global active_fixation
    if active_fixation is None:
        return
    fixation = active_fixation
    stamp = capture_task_event("fixation_offset", **fixation["context"])
    # The flip time is assigned by timeOnFlip immediately before this callback.
    stamp["flip_time_s"] = fixation["offset_flip"]["flip_time_s"]
    trial = fixation["trial"]
    if trial is not None:
        trial.update(
            fixation_offset=stamp["wall_time_ns"] / 1e9,
            fixation_offset_perf_ns=stamp["perf_counter_ns"],
            fixation_offset_flip_s=stamp["flip_time_s"],
            fixation_duration_actual_s=(stamp["perf_counter_ns"] - trial["fixation_onset_perf_ns"]) / 1e9,
        )
        save_trial(trial)
    active_fixation = None


def finish_image(stamp, trial):
    global active_image
    trial.update(
        image_offset=stamp["wall_time_ns"] / 1e9,
        image_offset_perf_ns=stamp["perf_counter_ns"], image_offset_flip_s=stamp["flip_time_s"],
        image_offset_tobii_us=stamp.get("tobii_system_time_us"),
        image_duration_actual_s=(stamp["perf_counter_ns"] - trial["image_onset_perf_ns"]) / 1e9,
    )
    active_image = None
    save_trial(trial)


def finalize_session(status="failed", reason="Experiment ended before normal completion"):
    global session_finalized, active_image
    if session_finalized:
        return
    session_finalized = True
    try:
        if active_image is not None:
            trial = active_image
            stamp = queue_flip_event("image_offset", **trial_context(trial))
            win.flip()
            finish_image(stamp, trial)
        elif active_fixation is not None:
            win.flip()  # End the visible fixation and run its queued offset callback.
        if current_trial is not None and current_trial["trial_status"] == "running":
            current_trial.update(trial_status=status, trial_reason=reason,
                                 trial_end=time.time(), trial_end_perf_ns=time.perf_counter_ns())
            save_trial(current_trial)
        try:
            stop_devices()
        except Exception as exc:
            session_metadata["device_shutdown_error"] = str(exc)
            if status == "complete":
                status, reason = "failed", "Device shutdown failed: " + str(exc)
        store.append_batch([{"event_type": "device_metadata", "devices": get_device_metadata()}])
        session_metadata.update(status=status, reason=reason,
                                finished_at=datetime.now().astimezone().isoformat())
        capture_task_event("session_snapshot", session=session_metadata)
        try:
            flush_task_events()
        except PrimaryLogError as exc:
            print("PRIMARY DATA ERROR:", exc)
            session_metadata.update(status="failed", reason=str(exc))
    finally:
        try:
            stop_devices()
        finally:
            win.close()
            # Flush recording, export the small task workbook, and finish the
            # eye workbook already being built by its independent process.
            try:
                store.close()
            except PrimaryLogError as exc:
                print("RECORDING ERROR:", exc, "Recover complete records from", task_event_file)
                return
            print("Recording stopped. Saving Excel files...")
            export_excel()
            try:
                eye_file = export_eye_workbook(task_event_file, store)
                if eye_file:
                    print("Eye recording saved:", eye_file)
            except Exception as exc:
                print("Eye Excel export failed:", exc, "Rebuild it from", task_event_file)


def close_task_event_log():
    finalize_session()


register_session_finalizer(finalize_session)
atexit.register(finalize_session)
capture_task_event("session_snapshot", session=session_metadata)
flush_task_events()


# =====================================================
# EXIT
# =====================================================

def check_quit():
    flush_task_events()
    if "q" in event.getKeys(keyList=["q"]):
        finalize_session("aborted", "Operator pressed Q")
        core.quit()
        
# =====================================================
# INSTRUCTION SCREEN
# =====================================================

def show_instruction(message):


    text.text = fix_persian_text(message)


    text.height = 40


    text.draw()


    win.flip()



    while True:


        check_quit()


        if "space" in event.getKeys():

            break


def show_section_break(message):
    """Keep the section-break message visible until the operator continues."""
    text.text = fix_persian_text(message)
    text.height = 40
    text.draw()
    win.flip()

    # Discard keys carried over from the trial; require Space to continue.
    event.clearEvents()
    while True:
        check_quit()
        text.text = fix_persian_text(message)
        text.draw()
        win.flip()
        if "space" in event.getKeys():
            break






# =====================================================
# FIXATION POINT
# =====================================================

def fixation(duration=FIXATION_DURATION, trial=None, section=None):
    global active_fixation
    clock = core.Clock()
    context = trial_context(trial) if trial is not None else {"section": section, "trial_uid": None}
    stamp = queue_flip_event("fixation_onset", duration_s=duration, **context)
    win.callOnFlip(clock.reset)
    fixation_stim.draw()
    win.flip()
    if trial is not None:
        trial.update(fixation_onset=stamp["wall_time_ns"] / 1e9,
                     fixation_onset_perf_ns=stamp["perf_counter_ns"],
                     fixation_onset_flip_s=stamp["flip_time_s"], fixation_duration_s=duration)
        save_trial(trial)
    offset_flip = {}
    active_fixation = {"trial": trial, "context": context, "offset_flip": offset_flip}
    win.timeOnFlip(offset_flip, "flip_time_s")
    win.callOnFlip(finish_fixation)
    flush_task_events()
    while clock.getTime() < duration:
        check_quit()
        core.wait(min(0.01, max(0, duration - clock.getTime())))






# =====================================================
# BLACK SCREEN
# =====================================================

def black_screen():


    win.color="black"

    win.flip()

    core.wait(BLACK_SCREEN_DURATION)







# =====================================================
# QUESTION PAGE
# =====================================================

def prepare_question_page(items, title=None):
    button_position = (0, -win.size[1] / 2 + 45)
    # Reserve space below the questions for the footer and Next button.
    row_spacing = min(100, (180 - (button_position[1] + 135)) / max(1, len(items) - 1))
    y_positions = [180 - i * row_spacing for i in range(len(items))]
    option_positions = [-580, -480, -380, -280, -180]
    title_stim = visual.TextStim(
        win, text=fix_persian_text(title), color="white", font=FONT_NAME,
        height=40, pos=(300, 330), wrapWidth=700, autoLog=False,
    ) if title else None
    questions = [visual.TextStim(
        win, text=fix_persian_text(item), color="white", font=FONT_NAME,
        height=40, pos=(300, y), wrapWidth=850, autoLog=False,
    ) for item, y in zip(items, y_positions)]
    numbers, rings, selected_rings = [], [], []
    for y in y_positions:
        numbers.append([visual.TextStim(
            win, text=str(j + 1), color="white", font=FONT_NAME,
            height=38, pos=(x, y), autoLog=False,
        ) for j, x in enumerate(option_positions)])
        rings.append([visual.Circle(win, radius=30, edges=64, lineColor=(0.35, 0.35, 0.35),
                                    lineWidth=2, fillColor=None, pos=(x, y), autoLog=False)
                      for x in option_positions])
        selected_rings.append([visual.Circle(win, radius=32, edges=64, lineColor="white",
                                              lineWidth=3, fillColor=None, pos=(x, y), autoLog=False)
                               for x in option_positions])
    footer = visual.TextStim(win, text="", color="white", font=FONT_NAME, height=24,
                             pos=(0, button_position[1] + 75), wrapWidth=win.size[0] * 0.95,
                             autoLog=False)
    next_button = visual.Rect(win, width=220, height=56, pos=button_position,
                              fillColor=(-0.7, -0.7, -0.7), lineColor=(-0.4, -0.4, -0.4),
                              lineWidth=2, autoLog=False)
    next_label = visual.TextStim(win, text=fix_persian_text("بعدی"), color=(-0.3, -0.3, -0.3),
                                 font=FONT_NAME, height=30, pos=button_position, autoLog=False)
    return (title_stim, questions, numbers, rings, selected_rings, footer,
            y_positions, option_positions, next_button, next_label)


def show_question_page(items, page_number, image_id, section_name, trial_number,
                       image_order, image_trigger, image_onset, trial_start, title=None):
    mouse = event.Mouse(win=win, visible=True)
    mouse.clickReset()
    previous_mouse_down = bool(mouse.getPressed()[0])
    selected = [None] * len(items)
    rows = [None] * len(items)
    response_clock = core.Clock()
    last_footer_message = None
    last_button_ready = None
    check_quit()
    event.clearEvents(eventType="keyboard")
    stamp = queue_flip_event("question_onset", question_page=page_number, **trial_context(current_trial))
    win.callOnFlip(response_clock.reset)
    (title_stim, questions, numbers, rings, selected_rings, footer, ys, xs,
     next_button, next_label) = question_page_cache[page_number]
    while True:
        check_quit()
        ready = all(value is not None for value in selected)
        if title_stim:
            title_stim.draw()
        for i in range(len(items)):
            questions[i].draw()
            for j in range(5):
                rings[i][j].draw()
                numbers[i][j].draw()
                if selected[i] == j + 1:
                    selected_rings[i][j].draw()
        message = "برای تایید پاسخ ها و ادامه روی «بعدی» کلیک کنید. می توانید پاسخ ها را تغییر دهید." if ready else "برای هر سوال یک گزینه انتخاب کنید. پاسخ ها تا قبل از کلیک روی «بعدی» قابل تغییر هستند."
        if storage_warning:
            message += "\nذخیره اکسل معوق است؛ پاسخ ها در فایل پشتیبان ذخیره شده اند."
        if message != last_footer_message:
            footer.text = fix_persian_text(message)
            last_footer_message = message
        footer.draw()
        if ready != last_button_ready:
            next_button.fillColor = (0.1, 0.1, 0.1) if ready else (-0.7, -0.7, -0.7)
            next_button.lineColor = "white" if ready else (-0.4, -0.4, -0.4)
            next_label.color = "white" if ready else (-0.3, -0.3, -0.3)
            last_button_ready = ready
        next_button.draw()
        next_label.draw()
        win.flip()
        flush_task_events()
        confirm_clicked = False
        mouse_down = bool(mouse.getPressed()[0])
        if mouse_down and not previous_mouse_down:
            mx, my = mouse.getPos()
            button_x, button_y = next_button.pos
            if (abs(mx - button_x) <= next_button.width / 2
                    and abs(my - button_y) <= next_button.height / 2):
                confirm_clicked = ready
            hit = next(((i, j + 1) for i, y in enumerate(ys) for j, x in enumerate(xs)
                        if (mx - x) ** 2 + (my - y) ** 2 <= RESPONSE_HIT_RADIUS ** 2), None)
            if hit is not None:
                i, value = hit
                if selected[i] != value:
                    response = capture_task_event(
                        "response" if rows[i] is None else "response_revision",
                        question_page=page_number, item_id=i + 1, response=value,
                        mouse_position=[float(mx), float(my)], **trial_context(current_trial),
                    )
                    rt = (response["perf_counter_ns"] - stamp["perf_counter_ns"]) / 1e9
                    previous = rows[i]
                    row = {
                        **current_trial, "question_page": page_number, "item_id": i + 1,
                        "item_text": items[i], "response": value, "reaction_time": rt,
                        "timestamp": datetime.fromtimestamp(response["wall_time_ns"] / 1e9).astimezone().isoformat(),
                        "question_onset": stamp["wall_time_ns"] / 1e9,
                        "question_onset_perf_ns": stamp["perf_counter_ns"],
                        "question_onset_flip_s": stamp["flip_time_s"],
                        "response_status": "unconfirmed",
                        "revision_count": previous["revision_count"] + 1 if previous else 0,
                        "first_selection_time": previous["first_selection_time"] if previous else response["wall_time_ns"] / 1e9,
                        "first_selection_perf_ns": previous["first_selection_perf_ns"] if previous else response["perf_counter_ns"],
                        "first_reaction_time_s": previous["first_reaction_time_s"] if previous else rt,
                        "last_selection_time": response["wall_time_ns"] / 1e9,
                        "last_reaction_time_s": rt, "response_time": response["wall_time_ns"] / 1e9,
                        "response_perf_ns": response["perf_counter_ns"],
                    }
                    response["reaction_time_s"] = rt
                    response["revision_count"] = row["revision_count"]
                    selected[i], rows[i] = value, row
                    save_excel(row)
        previous_mouse_down = mouse_down
        if confirm_clicked:
            confirmation = capture_task_event("page_confirmed", question_page=page_number,
                                              confirmation_method="mouse_next",
                                              mouse_position=[float(mx), float(my)],
                                              **trial_context(current_trial))
            for row in rows:
                row.update(response_status="confirmed",
                           page_confirmation_time=confirmation["wall_time_ns"] / 1e9,
                           page_confirmation_perf_ns=confirmation["perf_counter_ns"],
                           page_confirmation_rt_s=(confirmation["perf_counter_ns"] - stamp["perf_counter_ns"]) / 1e9)
            save_excel(rows)
            return rows


# =====================================================
# LOAD IMAGES
# =====================================================

def get_images(folder):

    images=[]

    for file in os.listdir(folder):

        if file.lower().endswith(
            (".jpg",".jpeg",".png")
        ):

            images.append(file)


    return images


def image_geometry(folder, image_name, max_size=(900, 900)):

    path = os.path.join(folder, image_name)

    with Image.open(path) as image:

        source_width, source_height = image.size

    scale = min(max_size[0] / source_width, max_size[1] / source_height)

    display_size = (

        round(source_width * scale),

        round(source_height * scale),

    )

    return {

        "source_size": [source_width, source_height],

        "display_size": list(display_size),

        "position": [0, 0],

    }






# =====================================================
# RUN SECTION
# =====================================================

def run_section(images, section_name, start_order, trigger_map):
    global current_trial, active_image
    image_order = start_order
    for trial_number, image_name in enumerate(images, 1):
        check_quit()
        event.Mouse(win=win, visible=False)
        trial = {
            "participant_id": participant_id, "session_id": SESSION_ID,
            "trial_uid": f"{SESSION_ID}_{section_name}_{trial_number:02d}",
            "section": section_name, "trial_number": trial_number,
            "image_id": image_name, "image_order": image_order,
            "eeg_trigger_key": trigger_map[image_name] - 0x60,
            "trial_start": time.time(), "trial_start_perf_ns": time.perf_counter_ns(),
            "trial_status": "running", "image_duration": IMAGE_DURATION,
        }
        current_trial = trial
        save_trial(trial)
        stimulus = image_stimuli[section_name][image_name]
        onset = queue_flip_event("image_onset", **trial_context(trial))
        win.callOnFlip(stimulusClock.reset)
        label = f"{section_name}_image"
        attempted = send_marker_on_flip(win, trigger_map[image_name], label, trial_number,
                                        image_name, reset_stimulus_clock=False)
        stimulus.draw()
        start_flip_return = win.flip()
        active_image = trial
        attachFlipReturn(label, trial_number, start_flip_return)
        trial.update(image_onset=onset["wall_time_ns"] / 1e9,
                     image_onset_perf_ns=onset["perf_counter_ns"], image_onset_flip_s=onset["flip_time_s"],
                     image_onset_tobii_us=onset.get("tobii_system_time_us"),
                     trigger_attempted=bool(attempted))
        result = get_trigger_result(label, trial_number, image_name)
        trial["trigger_status"] = "skipped" if not attempted else "unknown"
        if result is not None:
            for field in ("postmessage_ok", "postmessage_error_down", "postmessage_error_char",
                          "postmessage_error_up", "postmessage_duration_ms"):
                trial[field] = result[field]
            trial.update(trigger_status="posted" if result["postmessage_ok"] else "post_failed",
                         trigger_post_begin_perf_ns=result["postmessage_begin_perf_ns"],
                         trigger_post_end_perf_ns=result["postmessage_end_perf_ns"])
        capture_task_event("trigger_result", **trial_context(trial),
                           trigger_attempted=trial["trigger_attempted"], trigger_status=trial["trigger_status"],
                           postmessage_ok=trial.get("postmessage_ok"), timing=result)
        save_trial(trial)
        if section_name == "Section3":
            save_row = {**trial, "question_page": None, "item_id": None,
                        "item_text": None, "response": None, "reaction_time": None,
                        "timestamp": datetime.now().astimezone().isoformat()}
            capture_task_event("rows_snapshot", rows=[save_row])
        # Timestamp capture and trigger submission precede durable logging.
        flush_task_events()
        # No image loading or Excel export during the image interval.
        while stimulusClock.getTime() < IMAGE_DURATION:
            check_quit()
            core.wait(0.001)
        offset = queue_flip_event("image_offset", **trial_context(trial))
        win.flip()
        finish_image(offset, trial)
        flush_task_events()
        core.wait(BLACK_SCREEN_DURATION)
        if section_name != "Section3":
            show_question_page(QUESTION_PAGE_1, 1, image_name, section_name, trial_number,
                               image_order, trigger_map[image_name], trial["image_onset"], trial["trial_start"])
            black_screen()
            final_answers = show_question_page(
                QUESTION_PAGE_2, 2, image_name, section_name, trial_number,
                image_order, trigger_map[image_name], trial["image_onset"], trial["trial_start"],
                title=QUESTION_PAGE_2_TITLE,
            )
        trial.update(trial_end=time.time(), trial_end_perf_ns=time.perf_counter_ns(), trial_status="complete")
        if section_name == "Section3":
            trial.update(trial_end=trial["image_offset"], trial_end_perf_ns=trial["image_offset_perf_ns"])
        else:
            trial.update(trial_end=final_answers[0]["page_confirmation_time"],
                         trial_end_perf_ns=final_answers[0]["page_confirmation_perf_ns"])
        save_trial(trial)
        flush_task_events()
        event.Mouse(win=win, visible=False)
        if section_name != "Section3" or trial_number < len(images):
            duration = SECTION3_FIXATION_DURATION if section_name == "Section3" else FIXATION_DURATION
            fixation(duration, trial=trial)
        image_order += 1
    return image_order







# =====================================================
# PREPARE IMAGES
# =====================================================


section1_images = get_images(

    SECTION1_FOLDER

)



section2_images = get_images(

    SECTION2_FOLDER

)

section3_images = get_images(SECTION3_FOLDER)

# Each section has its own image-to-digit assignment. The assignment is made
# before shuffling, so random presentation order does not change an image's
# BrainVision trigger. Digits are reused across sections; the section label
# and the known section boundaries distinguish them offline.
if len(section1_images) != 10:
    raise RuntimeError(f"Section 1 must contain exactly 10 images; found {len(section1_images)}.")
if len(section2_images) != 9:
    raise RuntimeError(f"Section 2 must contain exactly 9 images; found {len(section2_images)}.")
if len(section3_images) != 10:
    raise RuntimeError(f"Section 3 must contain exactly 10 images; found {len(section3_images)}.")
section1_trigger_map = {
    image_name: 0x60 + digit
    for digit, image_name in enumerate(sorted(section1_images))
}
section2_trigger_map = {
    image_name: 0x60 + digit
    for digit, image_name in enumerate(sorted(section2_images))
}
# S03 filenames are numbered 1 through 10. Sort numerically so 10 follows 9.
section3_trigger_map = {
    image_name: 0x60 + digit
    for digit, image_name in enumerate(
        sorted(section3_images, key=lambda name: int(Path(name).stem))
    )
}








# جلوگیری از تکرار تصویر


duplicate_images = set(section1_images).intersection(

    set(section2_images)

)



if len(duplicate_images) > 0:


    print(

        "Duplicate images:",

        duplicate_images

    )


    core.quit()







# Random ترتیب تصاویر


random.shuffle(section1_images)


random.shuffle(section2_images)

random.shuffle(section3_images)


image_geometry_cache = {}
image_stimuli = {}
for section, names in (("Section1", section1_images), ("Section2", section2_images), ("Section3", section3_images)):
    image_stimuli[section] = {}
    for name in names:
        geometry = image_geometry(SECTION_FOLDERS[section], name)
        image_geometry_cache[(section, name)] = geometry
        image_stimuli[section][name] = visual.ImageStim(
            win, image=os.path.join(SECTION_FOLDERS[section], name),
            size=geometry["display_size"], autoLog=False,
        )
question_page_cache = {
    1: prepare_question_page(QUESTION_PAGE_1),
    2: prepare_question_page(QUESTION_PAGE_2, QUESTION_PAGE_2_TITLE),
}
fixation_stim = visual.TextStim(win, text="+", color="white", font=FONT_NAME, height=70, autoLog=False)
try:
    session_metadata["refresh_rate_hz"] = win.getActualFrameRate()
except Exception:
    session_metadata["refresh_rate_hz"] = None
session_metadata["prepared_image_count"] = sum(len(images) for images in image_stimuli.values())
capture_task_event("session_snapshot", session=session_metadata)
flush_task_events()


capture_task_event("task_manifest", manifest=
        {

            "participant_id": participant_id,

            "session_id": SESSION_ID,

            "created_at": datetime.now().astimezone().isoformat(),

            "image_duration_s": IMAGE_DURATION,

            "fixation_duration_s": FIXATION_DURATION,

            "section3_fixation_duration_s": SECTION3_FIXATION_DURATION,

            "section3_has_questions": False,
            "fullscreen": FULLSCREEN,
            "primary_journal": task_event_file,

            "trigger_keys_globally_unique": False,

            "trigger_scheme_note": (

                "All three sections reuse Numpad digits 0-9 (Section 2 uses 0-8). Section and task-event context "

                "are required to disambiguate the repeated keys."

            ),

            "section1_order": section1_images,

            "section2_order": section2_images,

            "section3_order": section3_images,

            "section_excel_files": section_excel_files,

            "section1_trigger_keys": {

                name: code - 0x60 for name, code in section1_trigger_map.items()

            },

            "section2_trigger_keys": {

                name: code - 0x60 for name, code in section2_trigger_map.items()

            },

            "section3_trigger_keys": {
                name: code - 0x60 for name, code in section3_trigger_map.items()
            },

            "section1_image_geometry": {

                name: image_geometry_cache[("Section1", name)] for name in section1_images

            },

            "section2_image_geometry": {

                name: image_geometry_cache[("Section2", name)] for name in section2_images

            },

            "section3_image_geometry": {
                name: image_geometry_cache[("Section3", name)] for name in section3_images
            },

        }
)
flush_task_events()
# Confirm the output drive works before the introduction/first stimulus.
store.recording.checkpoint()
store.start_eye_export()


# =====================================================
# START
# =====================================================


show_instruction(

"""

به این آزمایش خوش آمدید.

در این آزمایش تعدادی تصویر مشاهده خواهید کرد.

هر تصویر برای مدت مشخصی نمایش داده می شود.

در دو بخش اول، پس از مشاهده هر تصویر چند سوال درباره آن نمایش داده خواهد شد.

در بخش سوم فقط تصاویر را مشاهده خواهید کرد و سوالی نمایش داده نمی شود.

لطفا پاسخ خود را با کلیک روی یکی از گزینه های ۱ تا ۵ مشخص کنید.

تا قبل از کلیک روی «بعدی» می توانید پاسخ ها را تغییر دهید.

پس از پاسخ به همه سوال های هر صفحه، برای تایید و ادامه روی «بعدی» کلیک کنید.

برای شروع آزمایش کلید SPACE را فشار دهید.

"""

)







# =====================================================
# SECTION 1
# =====================================================


next_order = run_section(

    section1_images,

    "Section1",

    1,

    section1_trigger_map

)







# =====================================================
# BREAK
# =====================================================


show_section_break(

"""

بخش اول آزمایش به پایان رسید.

لطفا در صورت نیاز تنظیمات دستگاه را انجام دهید.

برای شروع بخش دوم کلید SPACE را فشار دهید.

"""

)







# =====================================================
# FIXATION BEFORE SECTION 2
# =====================================================


fixation(section="Section2")







# =====================================================
# SECTION 2
# =====================================================


next_order = run_section(

    section2_images,

    "Section2",

    next_order,

    section2_trigger_map

)

show_section_break(
    """
بخش دوم آزمایش به پایان رسید.

لطفا در صورت نیاز تنظیمات دستگاه را انجام دهید.

در بخش سوم فقط تصاویر را مشاهده کنید و نیازی به پاسخ دادن به سوال نیست.

برای شروع بخش سوم کلید SPACE را فشار دهید.
"""
)

fixation(SECTION3_FIXATION_DURATION, section="Section3")

# Section 3 presents images without questions and saves one row per image.
run_section(
    section3_images,
    "Section3",
    next_order,
    section3_trigger_map,
)







# =====================================================
# END
# =====================================================


def show_end(message):
    end = visual.TextStim(win, text=fix_persian_text(message), color="white",
                          font=FONT_NAME, height=34, wrapWidth=1000)
    end.draw()
    win.flip()
    core.wait(3)
    finalize_session("complete", None)
    core.quit()







show_end(

"""

آزمایش به پایان رسید.

از همکاری شما سپاسگزاریم.

"""

)
