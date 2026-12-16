"""Guarded multi-target erase panel built from the shared drive-slot row."""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog
from tkinter import font as tkfont
from tkinter.scrolledtext import ScrolledText

import ttkbootstrap as ttk
from ttkbootstrap.constants import DISABLED, END, EW, NORMAL, NSEW, W

from clone_worker import CloneStatus
from erase_report import EraseReportStore
from erase_worker import (
    EMBEDDED_CDI_HEADER_REFERENCE, EraseError, EraseLevel, EraseMediaIdentity,
    EraseWorker, attest_destroy,
    identify_cfast_media, is_cfast_reader, prepare_failed_clear_destroy,
    prepare_unattached_destroy, record_associated_smart_card_outcome,
    record_clear_health_review, verified_clear_report,
)
from guarded_flash_safety import (
    DiskIdentity,
    ProtectedHardwareStore,
    ProtectedStoreError,
    list_guarded_candidates,
    scan_system_hardware,
)
from ui.slot_widget import SlotWidget
from ui.crystaldiskinfo_paste import CrystalDiskInfoPasteDialog
from ui.erase_authorization_dialog import ask_guarded_authorization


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
        self._media_by_slot: list[EraseMediaIdentity | None] = []
        self._slots: list[SlotWidget] = []
        self._workers: dict[int, EraseWorker] = {}
        self._queue: list[tuple[int, EraseLevel, str, int, Path | None, EraseMediaIdentity | None, str, str, str]] = []
        self._reports_by_slot: dict[tuple[int, EraseLevel], Path] = {}
        self._destroyed_slots: set[int] = set()
        self._records_window: tk.Toplevel | None = None
        self._health_window: tk.Toplevel | None = None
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
        if self._records_window is not None and self._records_window.winfo_exists():
            self._records_window.destroy()
        self._records_window = None
        if self._health_window is not None and self._health_window.winfo_exists():
            self._health_window.destroy()
        self._health_window = None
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
        ttk.Label(controls, text="MGC#:").grid(row=0, column=2, padx=(8, 4))
        mgc_entry = ttk.Entry(controls, textvariable=self._operator_var, width=18)
        mgc_entry.grid(
            row=0, column=3, padx=(0, 8), pady=6,
        )
        ttk.ToolTip(mgc_entry, text="Enter your MGC number (for example, 156798).")
        ttk.Button(controls, text="Start All", bootstyle="danger",
                   command=self._start_all).grid(row=0, column=4, padx=4)
        ttk.Button(controls, text="Stop All", bootstyle="danger-outline",
                   command=self._stop_all).grid(row=0, column=5, padx=4)
        self._refresh_button = ttk.Button(
            controls, text="Refresh Disks", bootstyle="warning-outline",
            command=self.refresh_targets,
        )
        self._refresh_button.grid(row=0, column=6, padx=(4, 8))
        ttk.Button(controls, text="Destruction Records", bootstyle="info-outline",
                   command=self._open_records).grid(row=0, column=7, padx=(0, 8))
        self._level_detail = ttk.StringVar()
        ttk.Label(controls, textvariable=self._level_detail, wraplength=900).grid(
            row=1, column=0, columnspan=8, sticky=W, padx=8, pady=(0, 6),
        )

        slots_frame = ttk.LabelFrame(self, text="Eligible Physical Drives")
        slots_frame.grid(row=3, column=0, sticky=NSEW, pady=(0, 8))
        slots_frame.columnconfigure(0, weight=1)
        slots_frame.rowconfigure(0, weight=1)
        colors = ttk.Style().colors
        self._slots_canvas = tk.Canvas(
            slots_frame, height=230, highlightthickness=0,
            background=getattr(colors, "inputbg", colors.bg),
        )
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
        self._log_visible = True
        self._log_toggle = ttk.Button(
            log_frame, text="Hide Log", bootstyle="secondary-outline",
            command=self._toggle_log,
        )
        self._log_toggle.grid(row=0, column=1, sticky="e", padx=6, pady=4)
        self._log_box = ScrolledText(log_frame, height=8, state=tk.DISABLED, wrap=tk.WORD)
        self._log_box.configure(
            background=getattr(colors, "inputbg", colors.bg),
            foreground=getattr(colors, "inputfg", colors.fg),
            insertbackground=getattr(colors, "inputfg", colors.fg),
            selectbackground=getattr(colors, "selectbg", colors.primary),
            selectforeground=getattr(colors, "selectfg", colors.fg),
        )
        self._log_box.grid(row=1, column=0, columnspan=2, sticky=NSEW, padx=4, pady=(0, 4))
        self._on_level_change()

    def _toggle_log(self) -> None:
        self._log_visible = not self._log_visible
        if self._log_visible:
            self._log_box.grid()
        else:
            self._log_box.grid_remove()
        self._log_toggle.configure(text="Hide Log" if self._log_visible else "Show Log")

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
        self._start_job(self._scan_targets, self._show_targets)

    def _scan_targets(self):
        rows = []
        for decision in list_guarded_candidates(self._store):
            media = None
            issue = ""
            if decision.eligible and is_cfast_reader(decision.disk):
                try:
                    media = identify_cfast_media(decision.disk)
                except EraseError as exc:
                    issue = str(exc)
            rows.append((decision, media, issue))
        return rows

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
        self._media_by_slot.clear()
        self._reports_by_slot.clear()
        self._destroyed_slots.clear()

    def _show_targets(self, result: object) -> None:
        saved = []
        try:
            if self._reports is None:
                self._reports = EraseReportStore()
            saved = self._reports.list_reports()
        except Exception as exc:
            self._log(f"[Records] Saved report lookup unavailable: {exc}")
        for item in result:
            decision, media, issue = item if isinstance(item, tuple) else (item, None, "")
            if not decision.eligible:
                self._log(f"[Target] EXCLUDED {decision.disk.description}: "
                          + "; ".join(decision.reasons))
                continue
            if is_cfast_reader(decision.disk) and media is None:
                self._log(f"[Target] EXCLUDED {decision.disk.description}: "
                          f"{issue or 'inserted card identity was not verified'}")
                continue
            idx = len(self._disks)
            self._disks.append(decision.disk)
            self._media_by_slot.append(media)
            for path, report in saved:
                target = report.get("target")
                if not isinstance(target, dict):
                    continue
                if report.get("level") == EraseLevel.CLEAR.value:
                    try:
                        verified_clear_report(decision.disk, self._reports, path, media)
                    except EraseError:
                        continue
                    self._reports_by_slot.setdefault((idx, EraseLevel.CLEAR), path)
                elif (report.get("level") == EraseLevel.DESTROY.value
                      and target.get("stable_key") == decision.disk.stable_key
                      and target.get("descriptor_key") == decision.disk.descriptor_key
                      and target.get("disk_number") == decision.disk.disk_number
                      and target.get("media_identity") == (
                          {"model": media.model, "serial": media.serial,
                           "firmware": media.firmware, "size_bytes": media.size_bytes}
                          if media is not None else None
                      )
                      and report.get("status") in (
                          "pending_physical_destruction", "operator_attested_destroyed",
                      )):
                    self._reports_by_slot.setdefault((idx, EraseLevel.DESTROY), path)
                    if report["status"] == "operator_attested_destroyed":
                        self._destroyed_slots.add(idx)
            row = SlotWidget(
                self._slots_frame, slot_index=idx,
                on_start=self._start_slot, on_stop=self._stop_slot,
                on_confirm=lambda _idx: None, on_verify=self._verify_action,
                operation_label="Erasing", verify_label="Result", compact_layout=True,
            )
            row.grid(row=idx, column=0, sticky=EW, padx=4, pady=2)
            row.set_drive(self._slot_description(idx))
            ttk.Button(
                row, text="Copy ID", width=8, bootstyle="secondary-outline",
                command=lambda slot=idx: self._copy_authorization(slot),
            ).grid(row=0, column=5, sticky=W, padx=(0, 8), pady=4)
            self._slots.append(row)
        self._on_level_change()
        self._set_status(f"{len(self._disks)} guarded target(s). Each requires operator authorization.")

    def _slot_description(self, idx: int) -> str:
        disk = self._disks[idx]
        media = self._media_by_slot[idx]
        model = media.model if media is not None else disk.model
        serial = media.serial if media is not None else disk.serial
        if len(model) > 32:
            model = model[:29] + "..."
        size = (f"{disk.size_bytes / 1_000_000_000:.1f} GB"
                if disk.size_bytes >= 1_000_000_000 else f"{disk.size_bytes} bytes")
        return f"Disk {disk.disk_number}: {model} | {serial} | {size}"

    def _authorization_text(self, idx: int) -> str:
        disk = self._disks[idx]
        media = self._media_by_slot[idx]
        return f"{disk.disk_number} {media.serial}" if media is not None else str(disk.disk_number)

    def _copy_authorization(self, idx: int) -> None:
        if not self._active or not self._baseline_ready or idx >= len(self._disks):
            return
        self.clipboard_clear()
        self.clipboard_append(self._authorization_text(idx))
        self.update_idletasks()
        self._set_status(f"Copied authorization text for Disk {self._disks[idx].disk_number}.")

    def _on_level_change(self, _event=None) -> None:
        level = EraseLevel(self._level_var.get())
        detail = {
            EraseLevel.CLEAR: "One zero overwrite and full read-back of addressable bytes. Flash spare cells are not covered.",
            EraseLevel.PURGE: "Visible for planning; no validated device-native backend is available yet. Start is disabled.",
            EraseLevel.DESTROY: "Connected media requires a completed Clear first. Record physical destruction later, even after removal.",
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
                has_clear = (idx, EraseLevel.CLEAR) in self._reports_by_slot
                row.set_actions(start_label="Prepare", start_enabled=has_clear and not has_result,
                                verify_label="Recorded" if recorded_done else "Record Done",
                                verify_enabled=has_result and not recorded_done)
            else:
                row.set_actions(verify_label="Result", verify_enabled=has_result)

    def _authorize(self, idx: int) -> tuple[int, EraseLevel, str, int, Path | None, EraseMediaIdentity | None, str, str, str] | None:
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
            self._log("[Guarded] Enter your MGC# before authorization.")
            return None
        disk = self._disks[idx]
        media = self._media_by_slot[idx]
        clear_path = None
        if level == EraseLevel.DESTROY:
            clear_path = self._reports_by_slot.get((idx, EraseLevel.CLEAR))
            try:
                clear = verified_clear_report(disk, self._reports, clear_path, media)
            except EraseError as exc:
                self._log(f"[Disk {disk.disk_number}] Prepare Destroy denied: {exc}")
                return None
        label = ""
        label_evidence = ""
        smart_card_identity = ""
        if level == EraseLevel.CLEAR:
            label = simpledialog.askstring(
                "Record Media Label",
                f"Disk {disk.disk_number}: enter the software name, version, and identifiers "
                "printed on the media label. This text will be saved in the Clear report.",
                parent=self.winfo_toplevel(),
            )
            if label is None or not label.strip():
                self._log(f"[Disk {disk.disk_number}] Clear denied: media label is required.")
                return None
            label_evidence = simpledialog.askstring(
                "Label Evidence",
                "Enter a photo or inventory reference for this label (optional). "
                "Keep the referenced photo with your records.",
                parent=self.winfo_toplevel(),
            )
            if label_evidence is None:
                self._log(f"[Disk {disk.disk_number}] Clear authorization cancelled.")
                return None
            smart_card_identity = simpledialog.askstring(
                "Matching Smart Card",
                "Enter the game ID and any other printed ID on the matching smart card, "
                "if this media is part of a set (optional). Its destruction will be recorded separately.",
                parent=self.winfo_toplevel(),
            )
            if smart_card_identity is None:
                self._log(f"[Disk {disk.disk_number}] Clear authorization cancelled.")
                return None
        message = (
            f"{level.value} - Disk {disk.disk_number}\n{disk.description}\n"
            f"Stable identity: {disk.stable_key}\n\n"
            + (f"Inserted card: {media.model}, serial {media.serial}, "
               f"firmware {media.firmware}\n\n" if media is not None else "")
            + (f"Recorded media label: {label.strip()}\n\n" if level == EraseLevel.CLEAR else "")
            + (f"Matching smart card: {smart_card_identity.strip()}\n\n"
               if smart_card_identity.strip() else "")
            + ("This will overwrite every user-addressable byte on the selected disk."
               if level == EraseLevel.CLEAR else
               f"Verified Clear: {clear['attempt_id']} at {clear['completed_utc']}. "
               "Confirm this media has not been written to or reused since that Clear. "
               "This records a pending physical-destruction handoff; it does not erase the disk.")
        )
        expected_entry = self._authorization_text(idx)
        entered = ask_guarded_authorization(
            self.winfo_toplevel(), title=f"Authorize {level.value}",
            message=message, expected_text=expected_entry,
        )
        if entered is None or entered.strip() != expected_entry:
            self._log(f"[Disk {disk.disk_number}] Authorization declined or incorrect.")
            return None
        return (idx, level, operator, disk.disk_number, clear_path, media,
                label, label_evidence, smart_card_identity)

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
            (idx, level, operator, number, clear_path, media, label,
             label_evidence, smart_card_identity) = self._queue.pop(0)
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
                clear_report_path=clear_path,
                media_identity=media,
                media_label=label,
                label_evidence_reference=label_evidence,
                associated_smart_card_identity=smart_card_identity,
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
            self._slots[idx].set_drive(self._slot_description(idx))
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
                self._slots[idx].set_drive(self._slot_description(idx))
        self._on_level_change()
        self._notify_busy()

    def _verify_action(self, idx: int) -> None:
        level = EraseLevel(self._level_var.get())
        path = self._reports_by_slot.get((idx, level))
        if path is None:
            return
        if self._reports is None:
            return
        if level == EraseLevel.DESTROY:
            self._open_records(path)
            return
        self._open_health_review(path)

    def _open_records(self, selected_path: Path | None = None) -> None:
        if self._records_window is not None and self._records_window.winfo_exists():
            self._records_window.lift()
            self._refresh_records(selected_path)
            return
        window = tk.Toplevel(self)
        window.title("Destruction Records")
        window.geometry("940x830")
        window.minsize(880, 590)
        colors = ttk.Style().colors
        window.configure(background=colors.bg)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(1, weight=1)
        self._records_window = window
        header = ttk.Frame(window)
        header.grid(row=0, column=0, sticky=EW, padx=10, pady=8)
        header.columnconfigure(0, weight=1)
        ttk.Label(
            header, text="Clear and physical destruction are separate outcomes. "
            "Record destruction only after it has occurred.", wraplength=570,
        ).grid(row=0, column=0, sticky=W)
        self._deselect_record_button = ttk.Button(
            header, text="Deselect", bootstyle="secondary-outline",
            command=self._deselect_record, state=DISABLED,
        )
        self._deselect_record_button.grid(row=0, column=1, padx=(8, 4))
        ttk.Button(
            header, text="Media Without Interface", bootstyle="warning-outline",
            command=self._show_unattached_media,
        ).grid(row=0, column=2, padx=(4, 0))
        self._records_tree = ttk.Treeview(
            window, columns=("target", "level", "clear", "status", "created"),
            show="headings", height=3,
        )
        self._record_columns = (
            ("target", "Media"), ("level", "Level"),
            ("clear", "Clear"), ("status", "Outcome"),
            ("created", "Started UTC"),
        )
        for key, label in self._record_columns:
            self._records_tree.heading(key, text=label, anchor=W)
            self._records_tree.column(key, width=80, minwidth=60, stretch=False, anchor=W)
        self._records_tree.grid(row=1, column=0, sticky=NSEW, padx=10)
        self._record_rows: dict[str, tuple[Path, dict]] = {}
        self._record_detail = ttk.StringVar(value="Select a record to inspect its Clear link and status.")
        self._record_detail_label = ttk.Label(
            window, textvariable=self._record_detail, wraplength=880,
        )
        self._record_detail_label.grid(
            row=2, column=0, sticky=EW, padx=10, pady=6,
        )
        self._records_tree.bind("<<TreeviewSelect>>", self._show_record_detail)

        attestation = ttk.LabelFrame(
            window, text="Record media destruction and matching smart card outcome",
        )
        self._attestation_frame = attestation
        attestation.grid(row=3, column=0, sticky=EW, padx=10, pady=6)
        attestation.columnconfigure(1, weight=1, minsize=200)
        attestation.columnconfigure(3, weight=1, minsize=200)
        self._destroy_fields = {
            "method": ttk.StringVar(),
            "performed_by": ttk.StringVar(),
            "performed_at": ttk.StringVar(),
            "location": ttk.StringVar(),
            "evidence": ttk.StringVar(),
            "media_identity": ttk.StringVar(),
            "procedure_source": ttk.StringVar(),
            "associated_smart_card_status": ttk.StringVar(value="Unknown"),
            "associated_smart_card_identity": ttk.StringVar(),
            "associated_smart_card_evidence": ttk.StringVar(),
        }
        for index, (key, label) in enumerate((
            ("method", "Method"), ("performed_by", "Performed by"),
            ("performed_at", "When (ISO 8601 with timezone)"),
            ("location", "Location or provider"),
            ("evidence", "Evidence or disposal reference"),
            ("media_identity", "Physical media manufacturer / model / ID"),
            ("procedure_source", "Manufacturer or internal procedure reference (if any)"),
            ("associated_smart_card_status", "Associated smart card status"),
            ("associated_smart_card_identity", "Matching smart card game ID / printed ID"),
            ("associated_smart_card_evidence", "Smart card destruction evidence reference"),
        )):
            row, pair = divmod(index, 2)
            label_column = pair * 2
            ttk.Label(attestation, text=label, wraplength=190).grid(
                row=row, column=label_column, sticky=W, padx=6, pady=2,
            )
            if key == "method":
                editor = ttk.Combobox(
                    attestation, textvariable=self._destroy_fields[key],
                    values=("Fragmented into pieces", "Shredded", "Other documented method"),
                )
            elif key == "associated_smart_card_status":
                editor = ttk.Combobox(
                    attestation, textvariable=self._destroy_fields[key], state="readonly",
                    values=("Unknown", "Not destroyed", "Destroyed", "Not applicable"),
                )
            else:
                editor = ttk.Entry(attestation, textvariable=self._destroy_fields[key])
            editor.grid(row=row, column=label_column + 1, sticky=EW, padx=6, pady=2)
        ttk.Label(attestation, text="Procedure/instructions used").grid(
            row=5, column=0, sticky=W, padx=6, pady=3,
        )
        self._procedure_text = tk.Text(attestation, height=2, wrap=tk.WORD)
        self._procedure_text.configure(
            background=getattr(colors, "inputbg", colors.bg),
            foreground=getattr(colors, "inputfg", colors.fg),
            insertbackground=getattr(colors, "inputfg", colors.fg),
            selectbackground=getattr(colors, "selectbg", colors.primary),
            selectforeground=getattr(colors, "selectfg", colors.fg),
        )
        self._procedure_text.grid(row=5, column=1, columnspan=3, sticky=EW, padx=6, pady=3)
        ttk.Label(
            attestation, text="No manufacturer-specific procedure is verified for this model; "
                              "an empty source is recorded as unverified.", wraplength=790,
        ).grid(row=6, column=0, columnspan=4, sticky=W, padx=6, pady=3)
        ttk.Button(attestation, text="Attest Selected Record", bootstyle="danger-outline",
                   command=self._attest_selected_record).grid(
            row=7, column=2, columnspan=2, sticky=W, padx=6, pady=8,
        )
        ttk.Button(attestation, text="Record Smart Card Outcome", bootstyle="warning-outline",
                   command=self._record_smart_card_outcome).grid(
            row=7, column=0, columnspan=2, sticky=W, padx=6, pady=8,
        )
        ttk.Button(attestation, text="Prepare From Failed Clear", bootstyle="warning-outline",
                   command=self._prepare_failed_clear).grid(
            row=8, column=2, columnspan=2, sticky=W, padx=6, pady=(0, 8),
        )
        ttk.Button(attestation, text="Review Selected Clear Health", bootstyle="info-outline",
                   command=self._review_selected_clear).grid(
            row=8, column=0, columnspan=2, sticky=W, padx=6, pady=(0, 8),
        )

        unattached = ttk.LabelFrame(window, text="Media with no usable computer interface")
        self._unattached_frame = unattached
        unattached.grid(row=4, column=0, sticky=EW, padx=10, pady=6)
        unattached.columnconfigure(1, weight=1)
        self._unattached_fields = {
            "description": ttk.StringVar(), "identifier": ttk.StringVar(),
            "reason": ttk.StringVar(),
        }
        for row, (key, label) in enumerate((
            ("description", "Media description"),
            ("identifier", "Serial, asset tag, or unique identifier"),
            ("reason", "Why the media cannot be connected for Clear"),
        )):
            ttk.Label(unattached, text=label).grid(row=row, column=0, sticky=W, padx=6, pady=3)
            ttk.Entry(unattached, textvariable=self._unattached_fields[key]).grid(
                row=row, column=1, sticky=EW, padx=6, pady=3,
            )
        ttk.Button(unattached, text="Prepare Exception Record", bootstyle="warning-outline",
                   command=self._prepare_unattached).grid(
            row=3, column=1, sticky=W, padx=6, pady=8,
        )
        self._refresh_records(selected_path)

    def _show_record_list(self) -> None:
        self._record_detail_label.grid_remove()
        self._attestation_frame.grid_remove()
        self._unattached_frame.grid_remove()
        self._deselect_record_button.configure(state=DISABLED)

    def _deselect_record(self) -> None:
        selected = self._records_tree.selection()
        if selected:
            self._records_tree.selection_remove(*selected)
        self._records_tree.focus("")
        self._show_record_list()

    def _show_unattached_media(self) -> None:
        self._deselect_record()
        self._unattached_frame.grid()
        self._deselect_record_button.configure(state=NORMAL)

    def _refresh_records(self, selected_path: Path | None = None) -> None:
        tree = self._records_tree
        self._show_record_list()
        tree.delete(*tree.get_children())
        self._record_rows.clear()
        try:
            if self._reports is None:
                self._reports = EraseReportStore()
            records = self._reports.list_reports()
        except Exception as exc:
            self._record_detail.set(f"Report directory unavailable: {exc}")
            return
        for path, report in records:
            target = report.get("target", {})
            if not isinstance(target, dict):
                continue
            label = target.get("description") or (
                f"Disk {target.get('disk_number')}: {target.get('model', 'unknown')}"
            )
            clear = report.get("clear_before_destroy", {})
            if not isinstance(clear, dict):
                clear = {}
            if report.get("level") not in (EraseLevel.CLEAR.value, EraseLevel.DESTROY.value):
                continue
            key = str(path)
            self._record_rows[key] = (path, report)
            tree.insert("", END, iid=key, values=(
                label, report.get("level"),
                clear.get("status", "—") if report.get("level") == EraseLevel.DESTROY.value
                else report.get("status", "unknown"),
                report.get("status", "unknown"),
                report.get("started_utc", ""),
            ))
        self._fit_record_columns()
        if selected_path is not None and str(selected_path) in self._record_rows:
            tree.selection_set(str(selected_path))
            tree.see(str(selected_path))
            self._show_record_detail()

    def _fit_record_columns(self) -> None:
        tree = self._records_tree
        font = tkfont.Font(root=tree, font=ttk.Style().lookup("Treeview", "font") or "TkDefaultFont")
        rows = [tree.item(item, "values") for item in tree.get_children()]
        for index, (key, label) in enumerate(self._record_columns):
            values = [label, *(str(row[index]) for row in rows)]
            tree.column(key, width=max(60, max(font.measure(value) for value in values) + 24))

    def _show_record_detail(self, _event=None) -> None:
        selected = self._records_tree.selection()
        if not selected:
            self._show_record_list()
            return
        self._unattached_frame.grid_remove()
        self._record_detail_label.grid()
        self._attestation_frame.grid()
        self._deselect_record_button.configure(state=NORMAL)
        _path, report = self._record_rows[selected[0]]
        clear = report.get("clear_before_destroy", {})
        if not isinstance(clear, dict):
            clear = {}
        target = report.get("target", {})
        card = target.get("media_identity") if isinstance(target, dict) else None
        card_text = (
            f" | Card: {card.get('model')} / {card.get('serial')} / {card.get('firmware')}"
            if isinstance(card, dict) else ""
        )
        media_label = report.get("media_label")
        label_text = media_label.get("text", "") if isinstance(media_label, dict) else ""
        label_reference = (
            media_label.get("evidence_reference") if isinstance(media_label, dict) else None
        )
        label_reference_text = f" | Label photo/reference: {label_reference}" if label_reference else ""
        linked_smart_card = report.get("associated_smart_card")
        linked_smart_card_id = (
            linked_smart_card.get("identity") if isinstance(linked_smart_card, dict) else None
        )
        self._destroy_fields["associated_smart_card_identity"].set(linked_smart_card_id or "")
        self._destroy_fields["associated_smart_card_status"].set("Unknown")
        self._destroy_fields["associated_smart_card_evidence"].set("")
        smart_card_text = (
            f" | Matching smart card: {linked_smart_card_id} "
            f"({linked_smart_card.get('destruction_status', 'Unknown')})"
            if linked_smart_card_id and isinstance(linked_smart_card, dict) else ""
        )
        if report.get("level") == EraseLevel.CLEAR.value:
            reviews = report.get("health_reviews", [])
            health = reviews[-1].get("health_status", "unknown") if reviews else "not reviewed"
            self._record_detail.set(
                f"Clear attempt {report.get('attempt_id')} | {report.get('status')} | "
                f"written {report.get('bytes_written', 0)} bytes | "
                f"verified {report.get('bytes_verified', 0)} bytes | "
                f"CrystalDiskInfo: {health}{card_text}\n"
                f"Media label: {label_text or 'not recorded'}{smart_card_text}{label_reference_text}"
            )
            return
        summary = (
            f"Record {report.get('attempt_id')} | Clear: {clear.get('status')} "
            f"{clear.get('attempt_id', '')} | Destruction: {report.get('status')}"
        )
        if clear.get("reason"):
            summary += f" | Clear exception: {clear['reason']}"
        summary += (
            f"{card_text} | Media label: {label_text or 'not recorded'}"
            f"{smart_card_text}{label_reference_text}"
        )
        destruction = report.get("destruction")
        if isinstance(destruction, dict):
            smart_card = destruction.get("associated_smart_card")
            if isinstance(smart_card, dict):
                summary += f" | Associated smart card: {smart_card.get('status', 'Unknown')}"
                if smart_card.get("evidence_reference"):
                    summary += f" ({smart_card['evidence_reference']})"
        self._record_detail.set(summary)

    def _prepare_failed_clear(self) -> None:
        selected = self._records_tree.selection()
        if not selected:
            return
        path, report = self._record_rows[selected[0]]
        if report.get("level") != EraseLevel.CLEAR.value:
            return
        reason = simpledialog.askstring(
            "Failed Clear Exception",
            "Why can this Clear attempt not be completed? The failure report will be linked; "
            "no completed Clear will be claimed.", parent=self._records_window,
        )
        if not reason or not messagebox.askyesno(
            "Prepare Destruction Exception",
            "Record this failed Clear as an exception and prepare physical destruction? "
            "No disk command will be issued.",
            icon="warning", parent=self._records_window,
        ):
            return
        try:
            result = prepare_failed_clear_destroy(
                self._reports, operator=self._operator_var.get(),
                clear_report_path=path, exception_reason=reason,
            )
        except Exception as exc:
            messagebox.showerror("Exception Failed", str(exc), parent=self._records_window)
            return
        self._log(f"[Destroy] Failed Clear linked as an exception: {result.report_path}")
        self._refresh_records(result.report_path)

    def _review_selected_clear(self) -> None:
        selected = self._records_tree.selection()
        if not selected:
            return
        path, report = self._record_rows[selected[0]]
        if report.get("level") == EraseLevel.CLEAR.value:
            self._open_health_review(path)

    def _record_smart_card_outcome(self) -> None:
        selected = self._records_tree.selection()
        if not selected:
            return
        path, report = self._record_rows[selected[0]]
        if report.get("level") != EraseLevel.CLEAR.value:
            messagebox.showerror(
                "Select Clear Record", "Select the CFast Clear record for this matching set.",
                parent=self._records_window,
            )
            return
        fields = {key: value.get() for key, value in self._destroy_fields.items()}
        operator = self._operator_var.get().strip() or fields["performed_by"].strip()
        if not operator:
            messagebox.showerror(
                "MGC# Required", "Enter your MGC# in the main Erase panel or Performed by.",
                parent=self._records_window,
            )
            return
        if fields["associated_smart_card_status"] == "Destroyed" and not messagebox.askyesno(
            "Attest Smart Card Destruction",
            "Confirm the separately identified smart card has been destroyed. "
            "The CFast Clear result does not establish this.",
            icon="warning", parent=self._records_window,
        ):
            return
        try:
            outcome = record_associated_smart_card_outcome(
                self._reports, path, operator=operator,
                printed_identity=fields["associated_smart_card_identity"],
                status=fields["associated_smart_card_status"],
                evidence_reference=fields["associated_smart_card_evidence"],
            )
        except Exception as exc:
            messagebox.showerror("Smart Card Record Failed", str(exc), parent=self._records_window)
            return
        self._log(f"[Smart Card] {outcome['destruction_status']} recorded with Clear {path}")
        self._refresh_records(path)

    def _open_health_review(self, path: Path) -> None:
        try:
            report = self._reports.load(path)
            if report.get("level") != EraseLevel.CLEAR.value:
                raise EraseError("selected record is not a Clear report")
        except Exception as exc:
            messagebox.showerror("Clear Report Unavailable", str(exc), parent=self.winfo_toplevel())
            return
        if self._health_window is not None and self._health_window.winfo_exists():
            self._health_window.destroy()
        window = tk.Toplevel(self)
        window.title("Clear and CrystalDiskInfo Health Review")
        window.geometry("700x470")
        window.configure(background=ttk.Style().colors.bg)
        window.columnconfigure(1, weight=1)
        self._health_window = window
        target = report.get("target", {})
        if not isinstance(target, dict):
            target = {}
        card = target.get("media_identity")
        card_label = (
            f"Card {card.get('model')} serial {card.get('serial')} firmware {card.get('firmware')}"
            if isinstance(card, dict) else "No separate card identity"
        )
        clear_status = report.get("status", "unknown")
        if clear_status == "completed_clear":
            clear_status = "completed; full read-back passed"
        ttk.Label(
            window,
            text=f"Clear: {clear_status} | Disk {target.get('disk_number')} "
                 f"{target.get('model')} | {target.get('serial')}\n"
                 f"{card_label}\n"
                 f"Report: {path}\n"
                 "Compare the CrystalDiskInfo model/serial with this target. "
                 "Health does not change Clear into Purge or Destroy.",
            wraplength=670,
        ).grid(row=0, column=0, columnspan=2, sticky=W, padx=10, pady=10)
        fields = {
            "identity": ttk.StringVar(), "status": ttk.StringVar(value="Unknown"),
            "raw05": ttk.StringVar(), "evidence": ttk.StringVar(),
            "notes": ttk.StringVar(),
        }
        for row, (key, label) in enumerate((
            ("identity", "CrystalDiskInfo model / serial"),
            ("status", "Health status"),
            ("raw05", "SMART 05 raw value (hex)"),
            ("evidence", "Screenshot or text-report reference"),
            ("notes", "Notes"),
        ), start=1):
            ttk.Label(window, text=label).grid(row=row, column=0, sticky=W, padx=10, pady=5)
            if key == "status":
                editor = ttk.Combobox(
                    window, textvariable=fields[key], state="readonly",
                    values=("Good", "Caution", "Bad", "Unknown"),
                )
            else:
                editor = ttk.Entry(window, textvariable=fields[key])
            editor.grid(row=row, column=1, sticky=EW, padx=10, pady=5)
        matched = ttk.BooleanVar(value=False)
        parsed_header_lines: tuple[str, ...] | None = None
        ttk.Checkbutton(
            window, text="I matched the CrystalDiskInfo drive to this Clear target",
            variable=matched,
        ).grid(row=6, column=0, columnspan=2, sticky=W, padx=10, pady=7)

        def open_paste_window() -> None:
            identity = card if isinstance(card, dict) else target

            def apply_parsed(result) -> None:
                nonlocal parsed_header_lines
                fields["identity"].set(result.observed_identity)
                fields["status"].set(result.health_status)
                fields["raw05"].set(result.smart_05_raw_hex)
                fields["evidence"].set(EMBEDDED_CDI_HEADER_REFERENCE)
                parsed_header_lines = result.target_header_lines
                matched.set(False)

            CrystalDiskInfoPasteDialog(
                window, model=str(identity.get("model") or ""),
                serial=str(identity.get("serial") or ""),
                firmware=str(identity.get("firmware") or ""),
                on_parsed=apply_parsed,
            )

        def save_review() -> None:
            try:
                review = record_clear_health_review(
                    self._reports, path, operator=self._operator_var.get(),
                    observed_identity=fields["identity"].get(),
                    health_status=fields["status"].get(),
                    reallocated_raw=fields["raw05"].get(),
                    evidence_reference=fields["evidence"].get(),
                    identity_match_attested=matched.get(), notes=fields["notes"].get(),
                    header_lines=parsed_header_lines,
                )
            except Exception as exc:
                messagebox.showerror("Health Review Failed", str(exc), parent=window)
                return
            self._log(f"[Health] CrystalDiskInfo {review['health_status']}: "
                      f"{review['recommendation']} for {path}")
            recommendation = {
                "destroy_recommended_for_health_review":
                    "Drive health is concerning; review it for destruction instead of reuse.",
                "no_reported_health_trigger":
                    "No health warning was entered. This does not establish a Purge result.",
                "health_inconclusive":
                    "Health is inconclusive; review the drive before reuse or disposition.",
            }[review["recommendation"]]
            if self._records_window is not None and self._records_window.winfo_exists():
                self._refresh_records(path)
            messagebox.showinfo(
                "Health Review Recorded",
                recommendation + "\nThis is advisory and does not change the Clear result.",
                parent=window,
            )
            window.destroy()

        ttk.Button(window, text="Paste CrystalDiskInfo Report",
                   command=open_paste_window).grid(row=7, column=0, sticky=W, padx=10, pady=10)
        ttk.Button(window, text="Record Health Review", bootstyle="info",
                   command=save_review).grid(row=7, column=1, sticky=W, padx=10, pady=10)

    def _prepare_unattached(self) -> None:
        if not self._operator_var.get().strip():
            messagebox.showerror("MGC# Required", "Enter your MGC# in the main Erase panel.",
                                 parent=self._records_window)
            return
        fields = {key: value.get().strip() for key, value in self._unattached_fields.items()}
        if not messagebox.askyesno(
            "Prepare Clear Exception",
            "Confirm this media has no usable computer interface for Clear. This records an exception, "
            "not a completed Clear or physical destruction.",
            icon="warning", parent=self._records_window,
        ):
            return
        try:
            result = prepare_unattached_destroy(
                self._reports, operator=self._operator_var.get(),
                description=fields["description"], identifier=fields["identifier"],
                clear_exception=fields["reason"],
            )
        except Exception as exc:
            messagebox.showerror("Record Failed", str(exc), parent=self._records_window)
            return
        self._log(f"[Destroy] Clear exception pending destruction: {result.report_path}")
        self._refresh_records(result.report_path)

    def _attest_selected_record(self) -> None:
        selected = self._records_tree.selection()
        if not selected:
            return
        path, report = self._record_rows[selected[0]]
        if report.get("status") != "pending_physical_destruction":
            return
        if not messagebox.askyesno(
            "Attest Physical Destruction",
            "Confirm the selected media was physically destroyed. The app cannot "
            "inspect the media or independently verify this attestation.",
            icon="warning", parent=self._records_window,
        ):
            return
        target = report.get("target", {})
        try:
            if not isinstance(target, dict):
                raise EraseError("destruction record has invalid media identity")
            disk = None if target.get("kind") == "unattached_media" else DiskIdentity(
                **{key: value for key, value in target.items()
                   if key in DiskIdentity.__dataclass_fields__}
            )
            fields = {key: value.get() for key, value in self._destroy_fields.items()}
            result = attest_destroy(
                disk, self._reports, path,
                operator=self._operator_var.get().strip() or fields["performed_by"].strip(),
                evidence=fields["evidence"], method=fields["method"],
                performed_by=fields["performed_by"], location=fields["location"],
                performed_at=fields["performed_at"],
                media_identity=fields["media_identity"],
                procedure_text=self._procedure_text.get("1.0", END),
                procedure_source=fields["procedure_source"],
                associated_smart_card_status=fields["associated_smart_card_status"],
                associated_smart_card_identity=fields["associated_smart_card_identity"],
                associated_smart_card_evidence=fields["associated_smart_card_evidence"],
            )
        except Exception as exc:
            messagebox.showerror("Attestation Failed", str(exc), parent=self._records_window)
            return
        self._log(f"[Destroy] Operator-attested physical destruction: {result.report_path}")
        for idx, current in enumerate(self._disks):
            if disk is not None and current.stable_key == disk.stable_key:
                self._destroyed_slots.add(idx)
        self._on_level_change()
        self._refresh_records(result.report_path)
