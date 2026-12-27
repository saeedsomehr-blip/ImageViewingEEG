# Image Viewing and Ratings with EEG Markers

This PsychoPy task presents 29 images in three sections. Participants rate each image in the first two sections and view the final section without answering questions. The task can record gaze with a Tobii tracker and send image markers to BrainVision Recorder on Windows.

## Set up the task

The study images are excluded from this repository. Place authorized copies under the three folders below, using the paths in [the image crosswalk](analysis/aoi_image_crosswalk.csv). The crosswalk links images to draft areas of interest (AOIs). One image has two annotation entries. Count unique task paths when checking the stimulus set.

Use a Windows PsychoPy environment with Pillow, NumPy, SciPy, openpyxl, arabic-reshaper and python-bidi. Install the **B Nazanin Bold** font and check the Persian text on the participant display. For gaze recording, use the device-compatible Tobii Pro SDK. The optional face-based calibration check requires a local `FaceA008.png` next to `tobii_calibration.py`.

```powershell
python verify_stimuli.py
python main_task_part3.py
```

The first command checks filenames and SHA-256 digests. Resolve any differences before running the second command. The launcher handles device shutdown. It opens a window by default. To request fullscreen, set `$env:TEST4_FULLSCREEN = "1"` before launch.

## Procedure

Enter a study ID and choose whether to record gaze. When Recorder is unavailable, the operator can continue without markers. Press **Space** at the introduction and after each section break.

| Section | Images | Digit assignment before shuffling | After each image |
| --- | ---: | --- | --- |
| S01 | 10 | Alphabetical order, 0?9 | Ratings and 2 s fixation |
| S02 | 9 | Alphabetical order, 0?8 | Ratings and 2 s fixation |
| S03 | 10 | Numeric order, 0?9 | 5 s fixation between images |

Section order is fixed. Each section is shuffled independently. Each image appears once for a nominal 12 seconds, fitted within 900 ? 900 pixels without stretching. The rating pages contain three and six items respectively. Participants can revise each 1?5 response before clicking **Next**, which becomes available after every item on the page has an answer. The brief black transitions are set to 20 ms. Physical durations depend on display refresh and scheduling.

## Markers and data

On the image flip, a PsychoPy callback posts numpad messages to the Recorder window. A successful post reports the Windows API result. Recorder does not acknowledge receipt through this interface. Digits repeat across sections, so use the section and saved stimulus plan to identify the image. Verify marker reception and physical onset alignment on the acquisition system before interpreting EEG latencies.

Each session in `data/` has a primary JSONL recording and a task workbook with trials, responses, stimulus assignments and trigger results. Tobii sessions also produce an eye workbook. Retain the JSONL file for timing, response revisions, gaze and recovery after interruption.

Run `python -m pytest -q tests` for simulated sessions, calibration review, interrupted recordings and exports. When all three image folders are absent, the simulation uses blank temporary files with the original dimensions. The task itself always requires local stimuli.

Recorded task version is `TEST4-2026-11-03-live-eye-export-v4`.
