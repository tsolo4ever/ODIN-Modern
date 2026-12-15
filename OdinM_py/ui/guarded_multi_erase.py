"""Guarded multi-target erase panel built from the shared drive-slot row."""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog
from tkinter.scrolledtext import ScrolledText

import ttkbootstrap as ttk
from ttkbootstrap.constants import DISABLED, END, EW, NORMAL, NSEW, W

from clone_worker import CloneStatus
from erase_report import EraseReportStore
from erase_worker import EraseLevel, EraseWorker, attest_destroy
from guarded_flash_safety import (
    DiskIdentity,
    ProtectedHardwareStore,
    ProtectedStoreError,
    list_guarded_candidates,
    scan_system_hardware,
)
from ui.slot_widget import SlotWidget


MODE_ERASE = "Guarded Multi Erase - Physical Drives & Removable"


class GuardedMultiEraseFrame(ttk.Frame):
    def __init__(self, parent, *, store=None, reports=None, max_concurrent=3,
                 on_busy_change=None, **kwargs):
        super().__init__(parent, padding=8, **kwargs)
        self._store = store or ProtectedHardwareStore()
        self._reports = reports
        self._max_concurrent = max(1, max_concurrent)
        self._on_busy_change = on_busy_change or (lambda _busy: None)
        self._active = False
        self._job_pending = False
        self._job_results: queue.Queue[tuple[bool, object]] = queue.Queue(maxsize=1)
        self._disks: list[DiskIdentity] = []
        self._slots: list[SlotWidget] = []
        self._workers: dict[int, EraseWorker] = {}
        self._queue: list[tuple[int, EraseLevel, str, int]] = []
        self._reports_by_slot: dict[tuple[int, EraseLevel], Path] = {}
        self._destroyed_slots: set[int] = set()
        self._build()

    @property
    def busy(self) -> bool:
        return self._job_pending or bool(self._workers) or bool(self._queue)

    def activate(self) -> None:
        self._active = True
        self._level_var.set(EraseLevel.CLEAR.value)
        self._clear_slots()
        self._set_status("Select an assurance level, then refresh guarded targets.")
        self._refresh_baseline()
        if self._baseline_ready:
            self.refresh_targets()

    def deactivate(self) -> None:
        if self.busy:
            raise RuntimeError("guarded erase work is still active")
        self._active = False
        self._clear_slots()
        self._reports_by_slot.clear()
        self._destroyed_slots.clear()

    def stop_all_and_join(self) -> None:
        self._queue.clear()
        workers = list(self._workers.values())
        for worker in workers:
            worker.stop()
        for worker in workers:
            worker.join()

    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)
        ttk.Label(
            self, text="GUARDED MULTI ERASE - MANUAL AUTHORIZATION REQUIRED",
            anchor="center", bootstyle="inverse-danger", padding=8,
            font=("TkDefaultFont", 12, "bold"),
        ).grid(row=0, column=0, sticky=EW, pady=(0, 8))

        protection = ttk.LabelFrame(self, text="Protected System Hardware")
        protection.grid(row=1, column=0, sticky=EW, pady=(0, 8))
        protection.columnconfigure(0, weight=1)
        self._protection_var = ttk.StringVar(value="Checking protected baseline…")
        ttk.Label(protection, textvariable=self._protection_var).grid(
            row=0, column=0, sticky=W, padx=8, pady=6,
        )
        self._scan_button = ttk.Button(
            protection, text="Scan System Hardware", bootstyle="danger-outline",
            command=self._scan_system_hardware,
        )
        self._scan_button.grid(row=0, column=1, padx=8, pady=6)
        self._baseline_ready = False

        controls = ttk.LabelFrame(self, text="Erase Level")
        controls.grid(row=2, column=0, sticky=EW, pady=(0, 8))
        controls.columnconfigure(1, weight=1)
        ttk.Label(controls, text="Level:").grid(row=0, column=0, padx=8, pady=6)
        self._level_var = ttk.StringVar(value=EraseLevel.CLEAR.value)
        self._level_combo = ttk.Combobox(
            controls, textvariable=self._level_var, state="readonly",
            values=tuple(level.value for level in EraseLevel), width=12,
        )
        self._level_combo.grid(row=0, column=1, sticky=W, pady=6)
        self._level_combo.bind("<<ComboboxSelected>>", self._on_level_change)
        self._operator_var = ttk.StringVar()
        ttk.Label(controls, text="Operator:").grid(row=0, column=2, padx=(8, 4))
        ttk.Entry(controls, textvariable=self._operator_var, width=18).grid(
            row=0, column=3, padx=(0, 8), pady=6,
        )
        ttk.Button(controls, text="Start All", bootstyle="danger",
                   command=self._start_all).grid(row=0, column=4, padx=4)
        ttk.Button(controls, text="Stop All", bootstyle="danger-outline",
                   command=self._stop_all).grid(row=0, column=5, padx=4)
        self._refresh_button = ttk.Button(
            controls, text="Refresh Disks", bootstyle="warning-outline",
            command=self.refresh_targets,
        )
        self._refresh_button.grid(row=0, column=6, padx=(4, 8))
        self._level_detail = ttk.StringVar()
        ttk.Label(controls, textvariable=self._level_detail, wraplength=900).grid(
            row=1, column=0, columnspan=7, sticky=W, padx=8, pady=(0, 6),
        )

        slots_frame = ttk.LabelFrame(self, text="Eligible Physical Drives")
        slots_frame.grid(row=3, column=0, sticky=NSEW, pady=(0, 8))
        slots_frame.columnconfigure(0, weight=1)
        slots_frame.rowconfigure(0, weight=1)
        self._slots_canvas = tk.Canvas(slots_frame, height=220, highlightthickness=0)
        self._slots_canvas.grid(row=0, column=0, sticky=NSEW)
        scrollbar = ttk.Scrollbar(slots_frame, orient="vertical", command=self._slots_canvas.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self._slots_canvas.configure(yscrollcommand=scrollbar.set)
        self._slots_frame = ttk.Frame(self._slots_canvas)
        self._slots_window = self._slots_canvas.create_window(
            (0, 0), window=self._slots_frame, anchor="nw",
        )
        self._slots_frame.bind("<Configure>", lambda _event: self._slots_canvas.configure(
            scrollregion=self._slots_canvas.bbox("all"),
        ))
        self._slots_canvas.bind("<Configure>", lambda event: self._slots_canvas.itemconfigure(
            self._slots_window, width=event.width,
        ))

        log_frame = ttk.LabelFrame(self, text="Erase Log")
        log_frame.grid(row=4, column=0, sticky=NSEW)
        log_frame.columnconfigure(0, weight=1)
        self._status_var = ttk.StringVar(value="Guarded erase inactive.")
        ttk.Label(log_frame, textvariable=self._status_var).grid(
            row=0, column=0, sticky=W, padx=6, pady=4,
        )
        self._log_box = ScrolledText(log_frame, height=8, state=tk.DISABLED, wrap=tk.WORD)
        self._log_box.grid(row=1, column=0, sticky=NSEW, padx=4, pady=(0, 4))
        self._on_level_change()

    def _log(self, text: str) -> None:
        self._log_box.configure(state=NORMAL)
        self._log_box.insert(END, text + "\n")
        self._log_box.see(END)
        self._log_box.configure(state=DISABLED)

    def _set_status(self, text: str) -> None:
        self._status_var.set(text)

    def _notify_busy(self) -> None:
        busy = self.busy
        self._refresh_button.configure(state=DISABLED if busy else NORMAL)
        self._level_combo.configure(state=DISABLED if busy else "readonly")
        self._on_busy_change(busy)

    def _refresh_baseline(self) -> None:
        exists = self._store.path.exists()
        try:
            self._baseline_ready = bool(self._store.load())
        except ProtectedStoreError as exc:
            self._baseline_ready = False
            self._log(f"[Protection] {exc}")
        self._protection_var.set(
            "Protected baseline loaded."
            if self._baseline_ready else
            "Baseline unavailable. Unplug targets, then scan system hardware."
        )
        self._scan_button.configure(
            text="Hardware Protected" if exists else "Scan System Hardware",
            state=DISABLED if exists or self.busy else NORMAL,
        )

    def _scan_system_hardware(self) -> None:
        if self.busy or self._store.path.exists():
            return
        approved = messagebox.askokcancel(
            "Scan Protected System Hardware",
            "Unplug EVERY erase target and all extra removable storage. "
            "Every attached disk will be permanently added to the protected baseline. Continue?",
            icon="warning", parent=self.winfo_toplevel(),
        )
        if approved:
            self._start_job(lambda: scan_system_hardware(self._store), self._scan_complete)

    def _scan_complete(self, result: object) -> None:
        self._log(f"[Protection] Protected {len(result.disks)} attached disk(s).")
        self._refresh_baseline()
        self.refresh_targets()

    def refresh_targets(self) -> None:
        if not self._active or self.busy:
            return
        self._clear_slots()
        self._refresh_baseline()
        if not self._baseline_ready:
            self._set_status("Protected baseline is required before target selection.")
            return
        self._set_status("Refreshing guarded inventory…")
        self._start_job(lambda: list_guarded_candidates(self._store), self._show_targets)

    def _start_job(self, operation, done) -> None:
        self._job_pending = True
        self._notify_busy()

        def run() -> None:
            try:
                self._job_results.put((True, operation()))
            except Exception as exc:
                self._job_results.put((False, exc))

        threading.Thread(target=run, daemon=True).start()
        self.after(75, lambda: self._poll_job(done))

    def _poll_job(self, done) -> None:
        try:
            ok, result = self._job_results.get_nowait()
        except queue.Empty:
            self.after(75, lambda: self._poll_job(done))
            return
        self._job_pending = False
        if ok:
            done(result)
        else:
            self._log(f"[Protection] Inventory failed: {result}")
            self._clear_slots()
            self._set_status("Inventory failed; no target is selectable.")
        self._notify_busy()

    def _clear_slots(self) -> None:
        for slot in self._slots:
            slot.destroy()
        self._slots.clear()
        self._disks.clear()
        self._reports_by_slot.clear()
        self._destroyed_slots.clear()

    def _show_targets(self, result: object) -> None:
        for decision in result:
            if not decision.eligible:
                self._log(f"[Target] EXCLUDED {decision.disk.description}: "
                          + "; ".join(decision.reasons))
                continue
            idx = len(self._disks)
            self._disks.append(decision.disk)
            row = SlotWidget(
                self._slots_frame, slot_index=idx,
                on_start=self._start_slot, on_stop=self._stop_slot,
                on_confirm=lambda _idx: None, on_verify=self._verify_action,
                operation_label="Erasing", verify_label="Result",
            )
            row.grid(row=idx, column=0, sticky=EW, padx=4, pady=2)
            row.set_drive(decision.disk.description)
            self._slots.append(row)
        self._on_level_change()
        self._set_status(f"{len(self._disks)} guarded target(s). Each requires typed authorization.")

    def _on_level_change(self, _event=None) -> None:
        level = EraseLevel(self._level_var.get())
        detail = {
            EraseLevel.CLEAR: "One zero overwrite and full read-back of addressable bytes. Flash spare cells are not covered.",
            EraseLevel.PURGE: "Visible for planning; no validated device-native backend is available yet. Start is disabled.",
            EraseLevel.DESTROY: "Records a pending physical-destruction handoff. The app cannot destroy media.",
        }[level]
        self._level_detail.set(detail)
        for idx, row in enumerate(self._slots):
            if idx in self._workers or any(item[0] == idx for item in self._queue):
                continue
            has_result = (idx, level) in self._reports_by_slot
            if level == EraseLevel.PURGE:
                row.set_actions(start_enabled=False, verify_label="Result")
            elif level == EraseLevel.DESTROY:
                recorded_done = idx in self._destroyed_slots
                row.set_actions(start_label="Prepare", start_enabled=not has_result,
                                verify_label="Recorded" if recorded_done else "Record Done",
                                verify_enabled=has_result and not recorded_done)
            else:
                row.set_actions(verify_label="Result", verify_enabled=has_result)

    def _authorize(self, idx: int) -> tuple[int, EraseLevel, str, int] | None:
        if not self._active or not self._baseline_ready or idx >= len(self._disks):
            return None
        level = EraseLevel(self._level_var.get())
        if level == EraseLevel.DESTROY and (idx, level) in self._reports_by_slot:
            return None
        if level == EraseLevel.PURGE:
            self._log("[Purge] No validated device-native backend is available; no command issued.")
            return None
        operator = self._operator_var.get().strip()
        if not operator:
            self._log("[Guarded] Enter the operator name before authorization.")
            return None
        disk = self._disks[idx]
        message = (
            f"{level.value} - Disk {disk.disk_number}\n{disk.description}\n"
            f"Stable identity: {disk.stable_key}\n\n"
            + ("This will overwrite every user-addressable byte on the selected disk."
               if level == EraseLevel.CLEAR else
               "This records a pending physical-destruction handoff; it does not erase the disk.")
            + f"\n\nType disk number {disk.disk_number} to authorize:"
        )
        entered = simpledialog.askstring(
            f"Authorize {level.value}", message, parent=self.winfo_toplevel(),
        )
        if entered is None or entered.strip() != str(disk.disk_number):
            self._log(f"[Disk {disk.disk_number}] Authorization declined or incorrect.")
            return None
        return idx, level, operator, disk.disk_number

    def _start_slot(self, idx: int) -> None:
        if idx in self._workers or any(item[0] == idx for item in self._queue):
            return
        approved = self._authorize(idx)
        if approved is not None:
            self._queue.append(approved)
            self._slots[idx].set_status(CloneStatus.QUEUED)
            self._notify_busy()
            self._drain()

    def _start_all(self) -> None:
        if not self._active or self.busy:
            return
        for idx in range(len(self._disks)):
            approved = self._authorize(idx)
            if approved is not None:
                self._queue.append(approved)
                self._slots[idx].set_status(CloneStatus.QUEUED)
        self._notify_busy()
        self._drain()

    def _drain(self) -> None:
        while self._queue and len(self._workers) < self._max_concurrent:
            idx, level, operator, number = self._queue.pop(0)
            disk = self._disks[idx]
            if self._reports is None:
                try:
                    self._reports = EraseReportStore()
                except Exception as exc:
                    self._slots[idx].set_status(CloneStatus.FAILED)
                    self._log(f"[Disk {number}] Report location unavailable: {exc}")
                    continue
            worker = EraseWorker(
                self, disk, self._store, self._reports, level, operator, number,
                on_progress=lambda phase, done, total, i=idx: self._progress(i, phase, done, total),
                on_done=lambda result, error, i=idx: self._done(i, result, error),
            )
            self._workers[idx] = worker
            self._slots[idx].set_status(CloneStatus.RUNNING)
            self._log(f"[Disk {number}] {level.value} operation started after explicit authorization.")
            worker.start()
        self._notify_busy()

    def _progress(self, idx: int, phase: str, done: int, total: int) -> None:
        if idx >= len(self._slots):
            return
        self._slots[idx].set_phase(phase)
        self._slots[idx].set_progress(int(done * 100 / total) if total else 0)

    def _done(self, idx: int, result, error) -> None:
        self._workers.pop(idx, None)
        disk = self._disks[idx]
        row = self._slots[idx]
        if error is not None:
            row.set_status(CloneStatus.FAILED)
            self._log(f"[Disk {disk.disk_number}] FAILED or indeterminate: {error}")
        elif result is not None:
            self._reports_by_slot[(idx, result.level)] = result.report_path
            if result.status == "completed_clear":
                row.set_status(CloneStatus.DONE)
                self._log(f"[Disk {disk.disk_number}] Clear complete and full read-back passed: {result.report_path}")
            elif result.status == "pending_physical_destruction":
                row.set_phase("pending")
                self._log(f"[Disk {disk.disk_number}] PENDING physical destruction: {result.report_path}")
            else:
                row.set_status(CloneStatus.STOPPED)
                self._log(f"[Disk {disk.disk_number}] {result.status}: {result.report_path}")
        self._on_level_change()
        self._drain()

    def _stop_slot(self, idx: int) -> None:
        queued = [item for item in self._queue if item[0] == idx]
        if queued:
            self._queue = [item for item in self._queue if item[0] != idx]
            self._slots[idx].set_drive(self._disks[idx].description)
            self._on_level_change()
        worker = self._workers.get(idx)
        if worker is not None:
            worker.stop()
            self._log(f"[Disk {self._disks[idx].disk_number}] Stop requested; outcome pending worker completion.")
        self._notify_busy()

    def _stop_all(self) -> None:
        queued_slots = {item[0] for item in self._queue}
        self._queue.clear()
        for idx, worker in self._workers.items():
            worker.stop()
            self._log(f"[Disk {self._disks[idx].disk_number}] Stop requested.")
        for idx in queued_slots:
            if idx not in self._workers:
                self._slots[idx].set_drive(self._disks[idx].description)
        self._on_level_change()
        self._notify_busy()

    def _verify_action(self, idx: int) -> None:
        level = EraseLevel(self._level_var.get())
        path = self._reports_by_slot.get((idx, level))
        if path is None:
            return
        if self._reports is None:
            return
        disk = self._disks[idx]
        if level == EraseLevel.DESTROY:
            evidence = simpledialog.askstring(
                "Record Physical Destruction",
                "Only after the media has been physically destroyed, enter its evidence or disposal reference:",
                parent=self.winfo_toplevel(),
            )
            if not evidence:
                return
            if not messagebox.askyesno(
                "Attest Physical Destruction",
                f"Confirm Disk {disk.disk_number} was physically destroyed? "
                "The app did not perform destruction.",
                icon="warning", parent=self.winfo_toplevel(),
            ):
                return
            try:
                result = attest_destroy(
                    disk, self._reports, path, operator=self._operator_var.get(), evidence=evidence,
                )
            except Exception as exc:
                self._log(f"[Disk {disk.disk_number}] Destruction attestation failed: {exc}")
            else:
                self._log(f"[Disk {disk.disk_number}] Operator-attested destruction: {result.report_path}")
                self._destroyed_slots.add(idx)
                self._slots[idx].set_actions(start_enabled=False, verify_label="Recorded")
            return
        messagebox.showinfo(
            "Clear Verification Result",
            f"The automatic full read-back result is in:\n{path}\n\n"
            "A read-back of zeros does not prove flash spare cells were purged.",
            parent=self.winfo_toplevel(),
        )
