"""Compact session records and independent Excel exports; no GUI imports."""

import argparse
import json
from pathlib import Path
from itertools import chain

from recording_storage import PrimaryLogError, RecordingWriter, read_records
from xlsx_output import write_xlsx


LEGACY_COLUMNS = [
    "participant_id", "section", "trial_number", "image_id", "image_order",
    "eeg_trigger_key", "image_onset", "image_duration", "question_page", "item_id",
    "item_text", "response", "reaction_time", "trial_start", "trial_end", "timestamp",
]
TRIAL_COLUMNS = [
    "session_id", "trial_uid", "participant_id", "section", "trial_number",
    "image_id", "image_order", "eeg_trigger_key", "trial_start", "trial_start_perf_ns",
    "trial_end", "trial_end_perf_ns", "trial_status", "trial_reason",
    "image_onset", "image_offset", "image_onset_perf_ns", "image_offset_perf_ns",
    "image_onset_flip_s", "image_offset_flip_s", "image_duration", "image_duration_actual_s",
    "image_onset_tobii_us", "image_offset_tobii_us",
    "fixation_onset", "fixation_offset", "fixation_onset_perf_ns", "fixation_offset_perf_ns",
    "fixation_onset_flip_s", "fixation_offset_flip_s", "fixation_duration_s",
    "fixation_duration_actual_s", "trigger_attempted", "trigger_status", "postmessage_ok",
    "postmessage_error_down", "postmessage_error_char", "postmessage_error_up",
    "postmessage_duration_ms", "trigger_post_begin_perf_ns", "trigger_post_end_perf_ns",
]
RESPONSE_COLUMNS = [
    "response_status", "revision_count", "question_onset", "question_onset_perf_ns",
    "question_onset_flip_s", "first_selection_time", "first_selection_perf_ns",
    "first_reaction_time_s", "response_time", "response_perf_ns", "last_selection_time",
    "last_reaction_time_s", "page_confirmation_time", "page_confirmation_perf_ns",
    "page_confirmation_rt_s", "session_status", "session_reason",
]
COLUMNS = list(dict.fromkeys(LEGACY_COLUMNS + TRIAL_COLUMNS + RESPONSE_COLUMNS))


class SessionStore:
    def __init__(self, journal_path, workbook_path):
        self.journal_path = Path(journal_path)
        self.workbook_path = Path(workbook_path)
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        self.recording = RecordingWriter(self.journal_path)
        self.rows = {}
        self.trials = {}
        self.session = {}
        self.manifest = {}
        self.devices = {}
        self.trigger_rows = []
        self.export_error = None
        self.recovery_path = None
        self.primary_failed = False
        self.eye_exporter = None

    def start_eye_export(self):
        """Start before timed presentation. No per-event export work is added."""
        options = eye_export_options(self)
        if options is None or self.eye_exporter is not None:
            return
        from eye_export import BackgroundEyeExport
        path = self.journal_path.with_name(self.journal_path.stem.removesuffix("_recording") + "_eye.xlsx")
        self.eye_exporter = BackgroundEyeExport(self.journal_path, path, options)
        if not self.eye_exporter.start():
            print("Background eye export unavailable; recording continues. Excel will be rebuilt at shutdown:",
                  (self.eye_exporter.result or {}).get("error"))

    def apply(self, record):
        kind = record["event_type"]
        if kind == "rows_snapshot":
            for row in record["rows"]:
                key = (row["trial_uid"], row.get("question_page"), row.get("item_id"))
                self.rows.setdefault(key, {}).update(row)
        elif kind == "trial_snapshot":
            trial = record["trial"]
            self.trials.setdefault(trial["trial_uid"], {}).update(trial)
        elif kind == "session_snapshot":
            self.session.update(record["session"])
        elif kind == "task_manifest":
            self.manifest.update(record["manifest"])
        elif kind == "device_metadata":
            self.devices.update(record["devices"])
        elif kind == "recording_summary":
            self.session["storage"] = record["storage"]
        elif kind == "trigger_timing":
            self.trigger_rows.append(record["trigger"])
        elif kind == "trigger_result" and record.get("timing"):
            self.trigger_rows.append(record["timing"])
        elif kind == "calibration":
            self.session["calibration"] = {"accepted": record["accepted"],
                                           "status": record["status"],
                                           "point_count": len(record["points"])}

    def _compact(self, record):
        kind = record["event_type"]
        if kind in ("session_snapshot", "trial_snapshot"):
            field = "session" if kind == "session_snapshot" else "trial"
            current = record[field]
            previous = self.session if field == "session" else self.trials.get(current["trial_uid"], {})
            delta = {key: value for key, value in current.items() if key not in previous or previous[key] != value}
            if not delta:
                return None
            if field == "trial":
                delta["trial_uid"] = current["trial_uid"]
            return {"event_type": kind, field: delta}
        if kind == "rows_snapshot":
            changes = []
            for row in record["rows"]:
                key = (row["trial_uid"], row.get("question_page"), row.get("item_id"))
                previous = self.rows.get(key, {})
                # Trial fields already have one owning record, rather than a
                # copy in every response and every page confirmation.
                delta = {name: value for name, value in row.items()
                         if name not in TRIAL_COLUMNS and (name not in previous or previous[name] != value)}
                if delta or not previous:
                    delta.update(trial_uid=key[0], question_page=key[1], item_id=key[2])
                    changes.append(delta)
            return {"event_type": kind, "rows": changes} if changes else None
        if kind == "device_metadata":
            delta = {key: value for key, value in record["devices"].items()
                     if key not in self.devices or self.devices[key] != value}
            return {"event_type": kind, "devices": delta} if delta else None
        return record

    def append_batch(self, records):
        if self.primary_failed:
            raise PrimaryLogError("The primary event log is unavailable; the task must stop.")
        if not records:
            return
        compact = []
        try:
            self.recording.check_health()
            for record in records:
                changed = self._compact(record)
                if changed is not None:
                    compact.append(changed)
                self.apply(record)
            self.recording.append_batch(compact)
        except PrimaryLogError:
            self.primary_failed = True
            raise

    def projected_rows(self):
        for row in self.rows.values():
            combined = {**row, **self.trials.get(row["trial_uid"], {})}
            combined["session_status"] = self.session.get("status")
            combined["session_reason"] = self.session.get("reason")
            yield combined

    def export(self):
        """Call only after recording closes. No temporary/pending output files."""
        if hasattr(self, "recording") and not self.recording.closed:
            raise RuntimeError("Excel export is allowed only after acquisition stops")
        try:
            session = {**self.session, "devices_at_end": self.devices or self.session.get("devices_at_end", {})}
            if hasattr(self, "recording"):
                session["storage"] = self.recording.stats()
            metadata = [["field", "value"]] + [
                [key, json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value]
                for key, value in session.items()]
            stimuli = [["section", "planned_order", "image_id", "eeg_trigger_key",
                        "source_width", "source_height", "display_width", "display_height", "position_x", "position_y"]]
            for number in (1, 2, 3):
                prefix = f"section{number}"
                for order, name in enumerate(self.manifest.get(prefix + "_order", []), 1):
                    geometry = self.manifest.get(prefix + "_image_geometry", {}).get(name, {})
                    stimuli.append([f"Section{number}", order, name,
                                    self.manifest.get(prefix + "_trigger_keys", {}).get(name),
                                    *geometry.get("source_size", [None, None]),
                                    *geometry.get("display_size", [None, None]),
                                    *geometry.get("position", [None, None])])
            trigger_columns = list(self.trigger_rows[0]) if self.trigger_rows else ["event", "trial_index", "picture", "postmessage_ok"]
            write_xlsx(self.workbook_path, [
                ("Experiment Data", chain([COLUMNS], ([row.get(column) for column in COLUMNS] for row in self.projected_rows()))),
                ("Trials", chain([TRIAL_COLUMNS], ([trial.get(column) for column in TRIAL_COLUMNS] for trial in self.trials.values()))),
                ("Session", iter(metadata)), ("Stimuli", iter(stimuli)),
                ("Triggers", chain([trigger_columns], ([row.get(column) for column in trigger_columns] for row in self.trigger_rows))),
            ], in_memory=True)
            self.export_error = None
            self.recovery_path = None
            return True
        except (OSError, ValueError) as exc:
            self.export_error = str(exc)
            return False

    def close(self):
        try:
            self.recording.close()
        except PrimaryLogError:
            if self.eye_exporter is not None:
                self.eye_exporter.abort()
            raise


def recover_workbook(journal_path, output_path=None):
    """Rebuild the intended Excel files, streaming past gaze records in memory."""
    journal_path = Path(journal_path)
    if output_path is None:
        stem = journal_path.stem.removesuffix("_task_events").removesuffix("_recording")
        suffix = "_task.xlsx" if journal_path.stem.endswith("_recording") else ".xlsx"
        output_path = journal_path.with_name(stem + suffix)
    store = SessionStore.__new__(SessionStore)
    store.workbook_path = Path(output_path)
    store.rows, store.trials, store.session = {}, {}, {}
    store.manifest, store.devices, store.trigger_rows = {}, {}, []
    store.export_error, store.recovery_path = None, None
    for record in read_records(journal_path):
        store.apply(record)
    if not store.session:
        raise ValueError("This event log has no recovery snapshots; use a journal from the updated TEST4 task.")
    if store.session.get("status") in (None, "running"):
        store.session.update(status="interrupted", reason="Recovered without a final session record")
    for trial in store.trials.values():
        if trial.get("trial_status") == "running":
            trial.update(trial_status="interrupted", trial_reason="Recovered incomplete trial")
    if not store.export():
        raise OSError(f"Recovery export failed: {store.export_error}; recording preserved at {journal_path}")
    export_eye_workbook(journal_path, store)
    return store.workbook_path


def eye_export_options(store):
    devices = store.devices or store.session.get("devices_at_end") or store.session.get("devices") or {}
    if devices.get("recording_start_system_us") is None:
        return None
    return dict(
        participant=store.session.get("participant_id", devices.get("participant_id", "")),
        recording_name=store.session.get("session_id", devices.get("session_id", "")),
        recording_start_system_us=devices["recording_start_system_us"],
        recording_start_wall_iso=devices["recording_start_wall_iso"],
        screen_size=tuple(store.session.get("screen_size_px") or (1920, 1080)),
        tracker_metadata=devices.get("tracker"),
    )


def export_eye_workbook(recording_path, store):
    """Finish live export, or rebuild from the source if a worker failed."""
    options = eye_export_options(store)
    if options is None:
        return None
    from tobii_recording import export_studio_xlsx
    path = Path(recording_path).with_name(Path(recording_path).stem.removesuffix("_recording") + "_eye.xlsx")
    exporter = getattr(store, "eye_exporter", None)
    if exporter is not None:
        if not store.recording.closed:
            raise RuntimeError("Finalizing eye Excel requires acquisition to stop")
        if exporter.finish(store.recording.counts["gaze"]):
            return path
        print("Background eye export failed; rebuilding from the intact recording:",
              (exporter.result or {}).get("error"))
    devices = store.devices or store.session.get("devices_at_end") or store.session.get("devices") or {}
    export_studio_xlsx(
        recording_path, path, **options, trials=list(store.trials.values()), manifest=store.manifest,
        recording_duration=((devices["recording_stop_system_us"] - devices["recording_start_system_us"]) / 1000
                            if devices.get("recording_stop_system_us") is not None else None),
    )
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Recover a TEST4 workbook from its primary event log.")
    parser.add_argument("journal", type=Path)
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    print(recover_workbook(arguments.journal, arguments.output))
