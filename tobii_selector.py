"""Interactive Tobii discovery/selection dialog.

Adapted from tools/shared_eye_tracking so discovery can be refreshed instead
of failing the experiment after a single empty SDK scan.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any


class SelectionCancelled(RuntimeError):
    pass


def _safe_attr(obj: Any, name: str, default: str = "n/a") -> str:
    try:
        value = getattr(obj, name, default)
        return default if value is None else str(value)
    except Exception:
        return default


def _tracker_row(tracker: Any):
    try:
        status = "OK ({:g} Hz)".format(float(tracker.get_gaze_output_frequency()))
    except Exception:
        status = "Detected"
    return (
        _safe_attr(tracker, "address"),
        _safe_attr(tracker, "device_name"),
        _safe_attr(tracker, "serial_number"),
        _safe_attr(tracker, "model"),
        status,
    )


class EyeTrackerSelector:
    def __init__(self, tr, title="Eye Tracker Selector", initial_error=None):
        self.tr = tr
        self.trackers = []
        self.selected = None
        self.initial_error = initial_error
        self.discovery_error = None
        self.continue_without_tracker = False

        self.root = tk.Tk()
        self.root.title(title)
        self.root.geometry("850x520")
        self.root.minsize(720, 430)
        self.root.attributes("-topmost", True)
        self.root.protocol("WM_DELETE_WINDOW", self._cancel)

        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill="both", expand=True)
        ttk.Label(
            outer, text="Available Tobii eye trackers",
            font=("Segoe UI", 15, "bold"),
        ).pack(anchor="w", pady=(0, 12))

        table_frame = ttk.Frame(outer)
        table_frame.pack(fill="both", expand=True)
        columns = ("host", "name", "serial", "model", "status")
        self.tree = ttk.Treeview(
            table_frame, columns=columns, show="headings", selectmode="browse"
        )
        labels = {
            "host": "Host", "name": "Name", "serial": "Serial",
            "model": "Model", "status": "Status",
        }
        widths = {"host": 220, "name": 150, "serial": 120,
                  "model": 120, "status": 120}
        for column in columns:
            self.tree.heading(column, text=labels[column])
            self.tree.column(column, width=widths[column], minwidth=80, anchor="w")
        scrollbar = ttk.Scrollbar(
            table_frame, orient="vertical", command=self.tree.yview
        )
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda _event: self._ok())
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._update_ok())

        self.message = ttk.Label(outer, text="")
        self.message.pack(anchor="w", pady=(10, 6))

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="Refresh", command=self.refresh).pack(side="left")
        self.ok_button = ttk.Button(
            buttons, text="OK", command=self._ok, state="disabled"
        )
        self.ok_button.pack(side="right", padx=(8, 0))
        self.skip_button = ttk.Button(
            buttons, text="Continue without eye tracker",
            command=self._skip, state="disabled",
        )
        self.skip_button.pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="Cancel", command=self._cancel).pack(side="right")

        self.root.bind("<Return>", lambda _event: self._ok())
        self.root.bind("<Escape>", lambda _event: self._cancel())
        self.refresh()

    def refresh(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.trackers = []
        self.discovery_error = None
        self.ok_button.configure(state="disabled")
        self.skip_button.configure(state="disabled")
        self.message.configure(text="Searching for Tobii eye trackers...")
        self.root.update_idletasks()
        try:
            if self.tr is None:
                raise RuntimeError(self.initial_error or "Tobii SDK is unavailable in this Python environment")
            self.trackers = list(self.tr.find_all_eyetrackers())
        except Exception as exc:
            self.discovery_error = exc
            self.message.configure(text="Discovery error: {}. You can retry or continue without eye tracking.".format(exc))
            self.skip_button.configure(state="normal")
            return

        for index, tracker in enumerate(self.trackers):
            self.tree.insert("", "end", iid=str(index), values=_tracker_row(tracker))
        if self.trackers:
            self.tree.selection_set("0")
            self.tree.focus("0")
            self.ok_button.configure(state="normal")
            self.skip_button.configure(state="disabled")
            self.message.configure(
                text="{} eye tracker(s) found. Select one and press OK.".format(
                    len(self.trackers)
                )
            )
        else:
            self.skip_button.configure(state="normal")
            self.message.configure(
                text=(
                    "No tracker found. Check tracker power, Ethernet/network, "
                    "Tobii Runtime and Eye Tracker Manager; press Refresh or continue without eye tracking."
                )
            )

    def _update_ok(self):
        self.ok_button.configure(
            state="normal" if self.tree.selection() else "disabled"
        )

    def _ok(self):
        selection = self.tree.selection()
        if not selection:
            return
        index = int(selection[0])
        if 0 <= index < len(self.trackers):
            self.selected = self.trackers[index]
            self._close()

    def _cancel(self):
        self.selected = None
        self._close()

    def _skip(self):
        if self.trackers:
            return
        self.continue_without_tracker = True
        self.selected = None
        self._close()

    def _close(self):
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def show(self):
        self.root.mainloop()
        if self.continue_without_tracker:
            return None
        if self.selected is None:
            raise SelectionCancelled("Eye-tracker selection was cancelled.")
        return self.selected


def choose_eye_tracker(tr, title="Eye Tracker Selector", initial_error=None):
    return EyeTrackerSelector(tr, title=title, initial_error=initial_error).show()
