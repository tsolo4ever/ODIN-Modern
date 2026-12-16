"""Prepare an ISO in the background and select the result for Multi Flash."""

import queue
import threading
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox

import ttkbootstrap as ttk

from iso_image import USB_IMAGE_SUFFIX, IsoPreparationCancelled, prepare_iso_image


class IsoPrepareDialog(tk.Toplevel):
    def __init__(self, parent, source: Path, on_ready: Callable[[Path, str], None]):
        super().__init__(parent)
        self.title("Prepare ISO for USB")
        self.transient(parent)
        self.resizable(False, False)
        self._source = source
        self._on_ready = on_ready
        self._cancel = threading.Event()
        self._events: queue.Queue[tuple[str, str]] = queue.Queue()
        self._destination: Path | None = None
        self._files_only = tk.BooleanVar(value=False)
        self._status = tk.StringVar(value="Save a USB disk image for Multi Flash.")

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=source.name, wraplength=430).pack(anchor="w")
        self._copy_option = ttk.Checkbutton(
            body, text="Copy files only (exFAT)", variable=self._files_only
        )
        self._copy_option.pack(anchor="w", pady=(12, 0))
        ttk.Label(body, textvariable=self._status, wraplength=430).pack(anchor="w", pady=10)
        self._progress = ttk.Progressbar(body, mode="indeterminate", length=430)
        self._progress.pack(fill="x")

        buttons = ttk.Frame(body)
        buttons.pack(anchor="e", pady=(12, 0))
        self._dismiss = ttk.Button(buttons, text="Cancel", command=self._request_close)
        self._dismiss.pack(side="left", padx=(0, 6))
        self._prepare = ttk.Button(buttons, text="Prepare…", command=self._start)
        self._prepare.pack(side="left")
        self.protocol("WM_DELETE_WINDOW", self._request_close)
        self.grab_set()
        self._prepare.focus_set()

    def _start(self) -> None:
        output = filedialog.asksaveasfilename(
            parent=self,
            title="Save USB disk image",
            initialdir=self._source.parent,
            initialfile=self._source.stem + USB_IMAGE_SUFFIX,
            defaultextension=USB_IMAGE_SUFFIX,
            filetypes=[("USB disk image", "*" + USB_IMAGE_SUFFIX)],
        )
        if not output:
            return
        self._destination = Path(output)
        self._cancel.clear()
        self._copy_option.state(["disabled"])
        self._prepare.state(["disabled"])
        self._status.set("Checking the ISO…")
        self._progress.start(15)
        threading.Thread(
            target=self._prepare_image,
            args=(self._destination, self._files_only.get()),
            name="prepare-iso",
        ).start()
        self.after(100, self._poll)

    def _prepare_image(self, destination: Path, files_only: bool) -> None:
        try:
            result = prepare_iso_image(
                self._source,
                destination,
                files_only=files_only,
                cancelled=self._cancel.is_set,
                report=lambda message: self._events.put(("status", message)),
            )
        except IsoPreparationCancelled:
            self._events.put(("cancelled", ""))
        except Exception as exc:
            self._events.put(("error", str(exc)))
        else:
            self._events.put(("ready", result))

    def _poll(self) -> None:
        while True:
            try:
                kind, message = self._events.get_nowait()
            except queue.Empty:
                self.after(100, self._poll)
                return
            if kind == "status":
                if not self._cancel.is_set():
                    self._status.set(message)
                continue
            self._progress.stop()
            destination = self._destination
            self._destination = None
            if kind == "error":
                messagebox.showerror("ISO preparation failed", message, parent=self)
                self._status.set("Choose how to prepare the ISO and try again.")
                self._copy_option.state(["!disabled"])
                self._prepare.state(["!disabled"])
                self._dismiss.state(["!disabled"])
            else:
                self.destroy()
                if kind == "ready" and destination is not None:
                    self._on_ready(destination, message)
            return

    def _request_close(self) -> None:
        if self._destination is None:
            self.destroy()
            return
        self._cancel.set()
        self._status.set("Cancelling ISO preparation…")
        self._dismiss.state(["disabled"])
