"""Modal guarded erase authorization with an in-dialog copy control."""

from __future__ import annotations

import tkinter as tk

import ttkbootstrap as ttk
from ttkbootstrap.constants import EW, W


class EraseAuthorizationDialog(tk.Toplevel):
    def __init__(self, parent, *, title: str, message: str, expected_text: str):
        super().__init__(parent)
        self.result: str | None = None
        self._expected_text = expected_text
        self.title(title)
        self.minsize(760, 350)
        self.configure(background=ttk.Style().colors.bg)
        self.transient(parent)
        self.columnconfigure(0, weight=1)
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _event: self._cancel())
        self.bind("<Return>", lambda _event: self._authorize())

        ttk.Label(self, text=message, wraplength=730, justify="left").grid(
            row=0, column=0, sticky=EW, padx=12, pady=(12, 14),
        )
        ttk.Label(self, text="Authorization ID").grid(
            row=1, column=0, sticky=W, padx=12,
        )
        copy_row = ttk.Frame(self)
        copy_row.grid(row=2, column=0, sticky=EW, padx=12, pady=(4, 12))
        copy_row.columnconfigure(0, weight=1)
        self._id_entry = ttk.Entry(copy_row)
        self._id_entry.insert(0, expected_text)
        self._id_entry.configure(state="readonly")
        self._id_entry.grid(row=0, column=0, sticky=EW, padx=(0, 8))
        self._copy_button = ttk.Button(copy_row, text="Copy ID", command=self._copy_id)
        self._copy_button.grid(row=0, column=1)

        ttk.Label(self, text="Paste or type the exact ID to authorize:").grid(
            row=3, column=0, sticky=W, padx=12,
        )
        self._entry = ttk.Entry(self)
        self._entry.grid(row=4, column=0, sticky=EW, padx=12, pady=(4, 6))
        self._status_var = ttk.StringVar()
        ttk.Label(self, textvariable=self._status_var).grid(
            row=5, column=0, sticky=W, padx=12,
        )
        buttons = ttk.Frame(self)
        buttons.grid(row=6, column=0, sticky=W, padx=12, pady=(12, 12))
        ttk.Button(buttons, text="Authorize", bootstyle="danger",
                   command=self._authorize).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Cancel", command=self._cancel).pack(side="left")

        self.update_idletasks()
        self.grab_set()
        self._entry.focus_set()

    def _copy_id(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self._expected_text)
        self.update_idletasks()
        self._status_var.set("ID copied. Paste it into the authorization field.")
        self._entry.focus_set()

    def _authorize(self) -> None:
        self.result = self._entry.get()
        self.destroy()

    def _cancel(self) -> None:
        self.destroy()


def ask_guarded_authorization(parent, *, title: str, message: str,
                              expected_text: str) -> str | None:
    dialog = EraseAuthorizationDialog(
        parent, title=title, message=message, expected_text=expected_text,
    )
    parent.wait_window(dialog)
    return dialog.result
