"""Paste and parse a CrystalDiskInfo report for one cleared target."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox
from tkinter.scrolledtext import ScrolledText

import ttkbootstrap as ttk
from ttkbootstrap.constants import EW, NSEW, W

from crystaldiskinfo_report import (
    CrystalDiskInfoHealth,
    CrystalDiskInfoParseError,
    parse_crystaldiskinfo_report,
)


class CrystalDiskInfoPasteDialog(tk.Toplevel):
    def __init__(self, parent, *, model: str, serial: str, firmware: str,
                 on_parsed):
        super().__init__(parent)
        self.title("Paste CrystalDiskInfo Report")
        self.geometry("780x540")
        self.configure(background=ttk.Style().colors.bg)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self._model = model
        self._serial = serial
        self._firmware = firmware
        self._on_parsed = on_parsed

        ttk.Label(
            self,
            text=f"Paste CrystalDiskInfo Edit > Copy text below. Odin will use only "
                 f"the section matching {model}, serial {serial}. "
                 "Parsing fills the review fields. The matched drive Header will be "
                 "embedded in the Clear report when you record the review. "
                 "You must still attest the drive match.",
            wraplength=750,
        ).grid(row=0, column=0, sticky=EW, padx=10, pady=10)
        colors = ttk.Style().colors
        self.text_box = ScrolledText(
            self, wrap="none", background=getattr(colors, "inputbg", colors.bg),
            foreground=getattr(colors, "inputfg", colors.fg),
            insertbackground=getattr(colors, "inputfg", colors.fg),
        )
        self.text_box.grid(row=1, column=0, sticky=NSEW, padx=10, pady=4)
        buttons = ttk.Frame(self)
        buttons.grid(row=2, column=0, sticky=W, padx=10, pady=10)
        self.parse_button = ttk.Button(
            buttons, text="Parse for This Target", bootstyle="info", command=self._parse,
        )
        self.parse_button.pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left")
        self.text_box.focus_set()

    def _parse(self) -> None:
        try:
            result: CrystalDiskInfoHealth = parse_crystaldiskinfo_report(
                self.text_box.get("1.0", "end-1c"),
                expected_model=self._model,
                expected_serial=self._serial,
                expected_firmware=self._firmware,
            )
        except CrystalDiskInfoParseError as exc:
            messagebox.showerror("CrystalDiskInfo Report Not Matched", str(exc), parent=self)
            return
        self._on_parsed(result)
        self.destroy()
