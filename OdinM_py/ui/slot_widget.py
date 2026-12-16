"""
slot_widget.py
One row representing a single drive slot (up to 5 slots total).
Shows: slot number, drive letter, label/size, status badge, progress bar,
start/stop button, and an independent disk-verification button.
"""

import ttkbootstrap as ttk
from ttkbootstrap.constants import *

from clone_worker import CloneStatus

# Status → (ttkbootstrap bootstyle, label text)
STATUS_STYLE = {
    CloneStatus.IDLE: ("secondary", "Empty"),
    CloneStatus.QUEUED: ("warning", "Queued"),
    CloneStatus.RUNNING: ("info", "Cloning"),
    CloneStatus.DONE: ("success", "Done"),
    CloneStatus.FAILED: ("danger", "Failed"),
    CloneStatus.STOPPED: ("warning", "Stopped"),
}


class SlotWidget(ttk.Frame):
    """
    A single drive-slot row.

    Callbacks:
      on_start(slot_index)    — user clicked Start
      on_stop(slot_index)     — user clicked Stop
      on_confirm(slot_index)  — user clicked the "Confirm" status badge to
                                 lock this slot onto its currently-detected
                                 disk number
      on_verify(slot_index)   — user clicked the inline "Verify Disk" button
    """

    def __init__(self, parent, slot_index: int, on_start, on_stop, on_confirm, on_verify,
                operation_label="Cloning", verify_label="Verify Disk",
                compact_layout=False,
                **kwargs):
        super().__init__(parent, **kwargs)
        self._idx = slot_index
        self._on_start = on_start
        self._on_stop = on_stop
        self._on_confirm = on_confirm
        self._on_verify = on_verify
        self._operation_label = operation_label
        self._verify_label = verify_label
        self._start_label = "Start"
        self._compact_layout = compact_layout
        self._awaiting_confirm = False
        self._build()
        self.reset()

    # ── build ─────────────────────────────────────────────────────────────────

    def _build(self):
        self.columnconfigure(2, weight=1)  # drive info column expands

        # Slot number label
        ttk.Label(self, text=f"Slot {self._idx + 1}", width=6, anchor=W).grid(
            row=0, column=0, padx=(0, 6), pady=4, sticky=W
        )

        # Status badge - doubles as the "Confirm" button while a detected
        # disk is awaiting lock-in (see set_awaiting_confirm()).
        self._status_lbl = ttk.Label(
            self, text="Empty", width=9, bootstyle="secondary-inverse", anchor=CENTER
        )
        self._status_lbl.grid(row=0, column=1, padx=(0, 8), pady=4)
        self._status_lbl.bind("<Button-1>", self._on_status_click)

        # Drive info (letter + label + size)
        self._info_var = ttk.StringVar(value="—")
        ttk.Label(
            self, textvariable=self._info_var, anchor=W,
            wraplength=520 if self._compact_layout else 0,
        ).grid(
            row=0, column=2, columnspan=6 if self._compact_layout else 1,
            padx=(0, 8), pady=4, sticky=EW
        )

        action_row = 1 if self._compact_layout else 0
        action_offset = -1 if self._compact_layout else 0

        # Progress bar
        self._progress_var = ttk.IntVar(value=0)
        self._pbar = ttk.Progressbar(
            self, variable=self._progress_var, maximum=100, length=160, bootstyle="info-striped"
        )
        self._pbar.grid(row=action_row, column=3 + action_offset, padx=(0, 8), pady=4)

        # Percentage label
        self._pct_var = ttk.StringVar(value="")
        ttk.Label(self, textvariable=self._pct_var, width=5, anchor=E).grid(
            row=action_row, column=4 + action_offset, padx=(0, 4), pady=4
        )

        # Transfer speed label
        self._speed_var = ttk.StringVar(value="")
        ttk.Label(
            self, textvariable=self._speed_var, width=9, bootstyle="secondary", anchor=W
        ).grid(row=action_row, column=5 + action_offset, padx=(0, 8), pady=4)

        # ETA label
        self._eta_var = ttk.StringVar(value="")
        ttk.Label(self, textvariable=self._eta_var, width=8, bootstyle="secondary", anchor=W).grid(
            row=action_row, column=6 + action_offset, padx=(0, 8), pady=4
        )

        # Start / Stop button
        self._btn = ttk.Button(
            self, text="Start", width=7, bootstyle="outline", command=self._on_btn_click
        )
        self._btn.grid(row=action_row, column=7 + action_offset, padx=(0, 6), pady=4)

        self._verify_btn = ttk.Button(
            self,
            text=self._verify_label,
            width=11,
            bootstyle="info-outline",
            command=self._on_verify_btn_click,
        )
        self._verify_btn.grid(row=action_row, column=8 + action_offset, pady=4)

    # ── public API ────────────────────────────────────────────────────────────

    def reset(self):
        """Clear slot — no drive present."""
        self._awaiting_confirm = False
        self._info_var.set("—")
        self._set_status(CloneStatus.IDLE)
        self._status_lbl.configure(cursor="")
        self._progress_var.set(0)
        self._pct_var.set("")
        self._speed_var.set("")
        self._eta_var.set("")
        self._btn.configure(text="Start", state=DISABLED, bootstyle="outline")
        self._verify_btn.configure(text=self._verify_label, state=DISABLED, bootstyle="outline")

    def set_drive(self, display: str):
        """Drive detected AND already confirmed/locked — show info, enable
        Start. Use set_awaiting_confirm() instead for a newly-seen disk that
        still needs the operator to lock it in."""
        self._awaiting_confirm = False
        self._info_var.set(display)
        self._set_ready_badge()
        self._status_lbl.configure(cursor="")
        self._progress_var.set(0)
        self._pct_var.set("0%")
        self._speed_var.set("")
        self._eta_var.set("")
        self._btn.configure(text="Start", state=NORMAL, bootstyle="success-outline")
        self._verify_btn.configure(
            text=self._verify_label, state=NORMAL, bootstyle="info-outline"
        )

    def set_awaiting_confirm(self, display: str):
        """Drive detected but NOT yet confirmed - show info, but Start stays
        disabled until the operator clicks the status badge (now reading
        "Confirm") to lock this slot onto this specific disk number."""
        self._awaiting_confirm = True
        self._info_var.set(display)
        self._status_lbl.configure(text="Confirm", bootstyle="warning-inverse", cursor="hand2")
        self._progress_var.set(0)
        self._pct_var.set("")
        self._speed_var.set("")
        self._eta_var.set("")
        self._btn.configure(text="Start", state=DISABLED, bootstyle="outline")
        self._verify_btn.configure(text=self._verify_label, state=DISABLED, bootstyle="outline")

    def confirm(self):
        """Operator confirmed - drop into the normal ready state (Start
        enabled). Called directly by app.py once the lock is recorded; does
        not go through set_drive()'s display argument since the drive info
        is already showing correctly from set_awaiting_confirm()."""
        self._awaiting_confirm = False
        self._set_ready_badge()
        self._status_lbl.configure(cursor="")
        self._btn.configure(text="Start", state=NORMAL, bootstyle="success-outline")
        self._verify_btn.configure(
            text=self._verify_label, state=NORMAL, bootstyle="info-outline"
        )

    def set_progress(self, pct: int):
        self._progress_var.set(pct)
        self._pct_var.set(f"{pct}%")

    def set_phase(self, phase: str):
        labels = {
            "preflight": "Preflight",
            "source_check": "Source Check",
            "write": "Writing",
            "verify": "Verifying",
            "policy": "Part Hash",
        }
        self._status_lbl.configure(
            text=labels.get(phase, phase.title()[:9]), bootstyle="info-inverse"
        )

    def set_speed(self, speed_str: str):
        self._speed_var.set(speed_str)

    def set_eta(self, eta_str: str):
        self._eta_var.set(eta_str)

    def set_status(self, status: CloneStatus, offer_verify: bool = False):
        self._set_status(status)
        if status == CloneStatus.QUEUED:
            self._btn.configure(text="Cancel", state=NORMAL, bootstyle="warning-outline")
            self._verify_btn.configure(text=self._verify_label, state=DISABLED, bootstyle="outline")
        elif status == CloneStatus.RUNNING:
            self._btn.configure(text="Stop", state=NORMAL, bootstyle="danger-outline")
            self._verify_btn.configure(text=self._verify_label, state=DISABLED, bootstyle="outline")
        elif status in (CloneStatus.DONE, CloneStatus.FAILED, CloneStatus.STOPPED):
            self._btn.configure(text="Start", state=NORMAL, bootstyle="success-outline")
            self._verify_btn.configure(
                text=self._verify_label, state=NORMAL, bootstyle="info-outline"
            )

    def set_actions(self, *, start_label="Start", start_enabled=True,
                    verify_label=None, verify_enabled=False):
        """Set operation-specific labels without changing flash callback wiring."""
        self._start_label = start_label
        if verify_label is not None:
            self._verify_label = verify_label
        self._btn.configure(
            text=start_label,
            state=NORMAL if start_enabled else DISABLED,
            bootstyle="success-outline" if start_enabled else "outline",
        )
        self._verify_btn.configure(
            text=self._verify_label,
            state=NORMAL if verify_enabled else DISABLED,
            bootstyle="info-outline" if verify_enabled else "outline",
        )

    def set_verifying(self):
        self._status_lbl.configure(text="Verifying", bootstyle="info-inverse")
        self._btn.configure(text="Start", state=DISABLED, bootstyle="outline")
        self._verify_btn.configure(text="Stop", state=NORMAL, bootstyle="danger-outline")

    # ── private ───────────────────────────────────────────────────────────────

    def _set_status(self, status: CloneStatus):
        style, text = STATUS_STYLE.get(status, ("secondary", "—"))
        if status == CloneStatus.RUNNING:
            text = self._operation_label[:9]
        self._status_lbl.configure(text=text, bootstyle=f"{style}-inverse")

    def _set_ready_badge(self):
        """A drive is confirmed and ready to flash - distinct from the true
        "Empty" (no drive at all) idle state, even though both are
        CloneStatus.IDLE under the hood."""
        self._status_lbl.configure(text="Ready", bootstyle="success-inverse")

    def _on_btn_click(self):
        text = self._btn.cget("text")
        if text == self._start_label:
            self._on_start(self._idx)
        else:
            self._on_stop(self._idx)

    def _on_verify_btn_click(self):
        if self._verify_btn.cget("text") == "Stop":
            self._on_stop(self._idx)
        else:
            self._on_verify(self._idx)

    def _on_status_click(self, event=None):
        if self._awaiting_confirm:
            self._on_confirm(self._idx)
