"""
app.py
OdinMApp — wires config, drive monitor, clone workers, and UI together.
"""

import os
import time
from collections import deque
from dataclasses import replace
from tkinter import messagebox

import ttkbootstrap as ttk
from ttkbootstrap.constants import *

from clone_worker import CloneStatus, CloneWorker
from config_manager import ConfigManager
from confirmed_disk import ConfirmationManager
from drive_manager import (
    DriveInfo,
    DriveMonitor,
    debug_probe_disks,
    get_removable_drives,
    is_disk_removable,
)
from hash_worker import HashStatus, HashWorker
from guarded_restore import (
    GuardedRestoreCoordinator,
    MultiFlashNativeRestoreWorker,
    requires_native_restore,
)
from odinm_version import VERSION_TEXT
from partition_reader import get_image_hash_region
from partition_waiter import PartitionTableWaiter
from pyimager_worker import PyImagerRestoreWorker, randomize_disk_signature
from runtime_interlock import wsl_bridge_running
from ui.flash_status_window import FlashStatusWindow
from ui.main_window import (
    MainWindow,
    NUM_SLOTS,
    call_flash_widget,
    format_eta,
    format_speed,
    sync_flash_widget,
)

APP_TITLE = f"OdinM_py v{VERSION_TEXT} — Multi-Drive Clone Tool"


MIN_WIDTH = 780
MIN_HEIGHT = 560

AUTO_CLONE_DELAY_MS = 5000  # let a newly inserted card settle before Auto-Flash

CONFIRM_LOCK_GRACE_MS = 15 * 60 * 1000  # preserve confirmation across a brief reconnect


class OdinMApp:
    def __init__(self, config: ConfigManager, *, confirmation_manager_factory=ConfirmationManager):
        self._config = config

        self._root = ttk.Window(
            title=APP_TITLE,
            themename=config.get_theme(),
            minsize=(MIN_WIDTH, MIN_HEIGHT),
        )
        self._root.geometry(f"{MIN_WIDTH}x{MIN_HEIGHT}")

        _icon = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "assets",
            "OdinM.ico",
        )
        if os.path.isfile(_icon):
            self._root.iconbitmap(_icon)

        self._window = MainWindow(self._root, config)
        self._guarded_restore = GuardedRestoreCoordinator(self._root, self._window)
        self._wsl_bridge_warning_shown = False
        self._wire_callbacks()

        # Drive slots: letter → slot index mapping
        self._drives: list[DriveInfo | None] = [None] * NUM_SLOTS
        self._workers: dict[
            int, CloneWorker | PyImagerRestoreWorker | MultiFlashNativeRestoreWorker
        ] = {}
        self._queue: list[int] = []  # slot indices waiting to start
        # slot → deque of (timestamp, pct) samples for rolling speed window
        self._speed_samples: dict[int, deque] = {}
        self._verify_workers: dict[int, HashWorker] = {}
        self._partition_waiters: dict[int, PartitionTableWaiter] = {}
        # disk numbers that just finished cloning — cleared when drive is removed
        # so the same physical card does not trigger a second auto-clone
        self._finished_disk_nums: set = set()
        # slot index -> disk_number currently shown in the flash widget
        # (None if empty) - see _mirror_drives_to_flash()
        self._flash_displayed_disk_nums: dict[int, int | None] = {}
        # disk_number -> pending after() job id for a delayed auto-clone
        # start, so a newly-inserted card gets a moment to settle before
        # auto-clone starts writing to it (see _on_drives_changed)
        self._auto_clone_pending: dict[int, str] = {}
        # slot index -> disk_number the operator has confirmed/locked in.
        # Nothing may flash (manual Start or auto-clone) until a slot's
        # current disk_number matches its entry here - see _confirm_slot().
        self._locked_disk_nums: dict[int, int] = {}
        # slot index -> pending after() job id for CONFIRM_LOCK_GRACE_MS,
        # started when a locked slot's disk is confirmed removed. Cancelled
        # if the same disk number comes back first.
        self._lock_expiry_jobs: dict[int, str] = {}
        self._flash_widget: FlashStatusWindow | None = None
        if self._config.get_show_flash_widget():
            self._show_flash_widget()

        self._confirmation = confirmation_manager_factory(self._root)
        self._monitor = DriveMonitor(self._root, self._on_drives_changed)
        self._monitor.refresh()  # populate the initial slot state on launch
        self._root.after_idle(self._show_startup_interlock_warning)

    def run(self):
        self._root.mainloop()

    def wait_for_flash_shutdown(self) -> None:
        """Finish active disk operations before main restores Windows automount."""
        workers = list(self._workers.values()) + list(self._verify_workers.values())
        if self._guarded_restore.worker is not None:
            workers.append(self._guarded_restore.worker)
        for waiter in self._partition_waiters.values():
            waiter.stop()
        for worker in workers:
            thread = worker._thread
            if thread is not None and thread.is_alive():
                worker.stop()
        for worker in workers:
            thread = worker._thread
            if thread is not None:
                thread.join()
        window = getattr(self, "_window", None)
        stop_erase = getattr(window, "stop_guarded_erase_and_join", None)
        if stop_erase is not None:
            stop_erase()
        self._confirmation.close()

    # ── callback wiring ───────────────────────────────────────────────────────

    def _wire_callbacks(self):
        self._window.on_start_slot = self._start_slot
        self._window.on_stop_slot = self._stop_slot
        self._window.on_confirm_slot = self._confirm_slot
        self._window.on_verify_slot = self._verify_slot
        self._window.on_start_all = self._start_all
        self._window.on_stop_all = self._stop_all
        self._window.on_refresh_disks = self._refresh_disks
        self._window.on_verify_image = self._verify_image
        self._window.on_configure_hashes = self._configure_hashes
        self._window.on_verify_stored = self._verify_stored
        self._window.on_make_image = self._make_image
        self._window.on_flash_widget_toggle = self._on_flash_widget_toggle
        self._window.on_request_guarded_mode = self._can_enter_guarded_mode
        self._window.on_guarded_mode_entered = self._enter_guarded_mode
        self._window.on_multi_mode_entered = self._return_to_multi_mode
        self._window.on_prepare_guarded_flash = self._prepare_guarded_flash
        self._window.on_stop_guarded_flash = self._guarded_restore.stop

    def _wsl_bridge_blocks(self, operation: str) -> bool:
        if not wsl_bridge_running():
            self._wsl_bridge_warning_shown = False
            return False
        message = (
            "WSL Bridge is running. Close it before using ODIN to clone, flash, "
            f"verify, or capture a disk. The requested {operation} was not started."
        )
        self._window.log(f"[Safety] {message}")
        if not self._wsl_bridge_warning_shown:
            messagebox.showwarning(
                "Close WSL Bridge first",
                message,
                parent=self._root,
            )
            self._wsl_bridge_warning_shown = True
        return True

    def _show_startup_interlock_warning(self) -> None:
        self._wsl_bridge_blocks("disk operation")

    def _prepare_guarded_flash(self, disk, plan) -> None:
        if self._wsl_bridge_blocks("guarded flash"):
            return
        self._guarded_restore.prepare(disk, plan)

    def _can_enter_guarded_mode(self) -> tuple[bool, str]:
        if self._confirmation.busy or any(self._confirmation.get(i) for i in range(NUM_SLOTS)):
            return False, "Remove isolated Multi Flash disks and finish confirmation first."
        active_workers = any(w.status == CloneStatus.RUNNING for w in self._workers.values())
        active_verifiers = any(w.status == HashStatus.RUNNING for w in self._verify_workers.values())
        if active_workers or active_verifiers or self._queue or self._partition_waiters:
            return False, "Stop all Multi Flash writes, queued work, and verification first."
        if any(
            isinstance(worker, MultiFlashNativeRestoreWorker)
            and worker.has_retained_locks
            for worker in self._workers.values()
        ):
            return False, "Remove locked Multi Flash disks before entering guarded mode."
        return True, ""

    def _enter_guarded_mode(self):
        for job in self._auto_clone_pending.values():
            self._root.after_cancel(job)
        self._auto_clone_pending.clear()
        self._monitor.pause()
        if self._flash_widget is not None and self._flash_widget.winfo_exists():
            self._flash_widget.withdraw()

    def _return_to_multi_mode(self):
        self._monitor.resume()
        self._monitor.refresh()
        if self._config.get_show_flash_widget():
            self._show_flash_widget()

    # ── drive monitor callback ────────────────────────────────────────────────

    def _on_drives_changed(self, drives: list[DriveInfo]):
        """Called only from a manual refresh (DriveMonitor.refresh()) now -
        never a continuous poll. Fills empty slots with newly-discovered
        disks. A disk matching a slot's pending confirm-lock expiry
        (reconnected within its 15-minute grace) reclaims that exact slot,
        resumes being watched, and needs no fresh Confirm click. Already-
        unconfirmed occupants refresh their metadata in place. Confirmed
        slots retain their own watcher and live operation state.
        """
        # Apply max drive size filter — keeps oversized drives (e.g. a dev
        # USB stick) out of slots and auto-clone entirely. 0 = no limit.
        max_gb = self._config.get_max_drive_gb()
        max_bytes = max_gb * (1 << 30) if max_gb > 0 else 0
        drives = [
            d for d in drives if max_bytes == 0 or d.size_bytes == 0 or d.size_bytes <= max_bytes
        ]

        # Cap how many removable disks get considered at all - already-
        # occupied slots' disks are never excluded by this (only new/
        # unassigned candidates compete for the remaining budget), so an
        # active slot can never be dropped just because more cards showed
        # up elsewhere. Extras beyond the cap are excluded the same way an
        # oversized drive already is above - never even reach slot
        # assignment.
        max_disks = self._config.get_max_disks()
        if max_disks > 0 and len(drives) > max_disks:
            already_occupied_nums = {d.disk_number for d in self._drives if d is not None}
            kept = [d for d in drives if d.disk_number in already_occupied_nums]
            candidates = sorted(
                (d for d in drives if d.disk_number not in already_occupied_nums),
                key=lambda d: d.disk_number,
            )
            room = max(0, max_disks - len(kept))
            drives = kept + candidates[:room]

        # Re-verify UNCONFIRMED occupied slots - these have no active watch
        # yet (watch_slot only starts once a slot is confirmed), so a
        # manual refresh is the only thing that can notice one of these
        # disappeared before the operator got to Confirm it.
        current_by_number = {d.disk_number: d for d in drives}
        for i in range(NUM_SLOTS):
            prev = self._drives[i]
            if prev is None:
                continue
            if self._locked_disk_nums.get(i) == prev.disk_number:
                continue  # confirmed - its own watch_slot() owns this
            if prev.disk_number in current_by_number:
                self._drives[i] = current_by_number[prev.disk_number]
                self._flash_displayed_disk_nums.pop(i, None)
                continue
            self._drives[i] = None
            self._confirmation.release(i)
            pending = self._auto_clone_pending.pop(prev.disk_number, None)
            if pending is not None:
                self._root.after_cancel(pending)
            self._window.log(
                f"[Slot {i + 1}] Disk no longer present — cleared (was awaiting confirm)."
            )

        occupied_disks = {d.disk_number for d in self._drives if d is not None}
        free_slots = [i for i in range(NUM_SLOTS) if self._drives[i] is None]
        newly_seen = sorted(
            (d for d in drives if d.disk_number not in occupied_disks),
            key=lambda d: d.disk_number,
        )

        still_unplaced = []
        for d in newly_seen:
            pending_slot = next(
                (i for i in free_slots
                 if i in self._lock_expiry_jobs
                 and self._locked_disk_nums.get(i) == d.disk_number),
                None,
            )
            if pending_slot is None:
                still_unplaced.append(d)
                continue
            free_slots.remove(pending_slot)
            self._reclaim_pending_slot(pending_slot, d)

        for slot, d in zip(free_slots, still_unplaced, strict=False):
            self._drives[slot] = d
            # Not confirmed yet - just settle-delay bookkeeping for auto-
            # clone; _auto_clone_delayed() still waits on Confirm before
            # ever actually starting anything.
            if (
                self._window.multi_flash_active
                and self._config.get_auto_clone()
                and d.disk_number not in self._auto_clone_pending
            ):
                self._window.log(
                    f"[Auto] New drive in slot {slot + 1} — waiting "
                    f"{AUTO_CLONE_DELAY_MS // 1000}s for it to settle"
                )
                self._auto_clone_pending[d.disk_number] = self._root.after(
                    AUTO_CLONE_DELAY_MS,
                    lambda idx=slot, dn=d.disk_number: self._auto_clone_delayed(idx, dn),
                )

        self._queue = [i for i in self._queue if self._drives[i] is not None]
        self._window.update_drives(self._drives, self._locked_disk_nums)
        self._window.log(f"[Drives] {len(drives)} removable drive(s) detected")
        self._mirror_drives_to_flash()

    def _on_slot_disk_missing(self, idx: int):
        """Called by this slot's own DriveMonitor.watch_slot() once its
        locked disk has been confirmed absent (2 consecutive per-disk
        checks) - completely independent of every other slot, since the
        watch only ever looks at this one disk number."""
        drive = self._drives[idx]
        disk_number = drive.disk_number if drive is not None else self._locked_disk_nums.get(idx)
        self._drives[idx] = None
        self._confirmation.release(idx)
        if disk_number is not None:
            self._finished_disk_nums.discard(disk_number)
            pending = self._auto_clone_pending.pop(disk_number, None)
            if pending is not None:
                self._root.after_cancel(pending)
            if idx in self._locked_disk_nums and idx not in self._lock_expiry_jobs:
                self._lock_expiry_jobs[idx] = self._root.after(
                    CONFIRM_LOCK_GRACE_MS,
                    lambda i=idx, dn=disk_number: self._expire_lock(i, dn),
                )
                # Keep looking for THIS slot's disk number specifically, so
                # it reclaims automatically within the grace period instead
                # of needing a manual "Refresh Disks" click.
                self._monitor.watch_for_return(
                    idx, disk_number,
                    on_return=lambda i=idx, dn=disk_number: self._on_slot_disk_returned(i, dn),
                )
        w = self._workers.get(idx)
        if isinstance(w, MultiFlashNativeRestoreWorker) and w.has_retained_locks:
            w.release_retained_locks()
            self._window.log(f"[Slot {idx + 1}] Retained volume lock released after removal.")
        verifier = self._verify_workers.get(idx)
        if verifier is not None and verifier.status == HashStatus.RUNNING:
            self._window.log(f"[Slot {idx + 1}] Drive removed during verification — aborting.")
            verifier.stop()
        waiter = self._partition_waiters.pop(idx, None)
        if waiter is not None:
            waiter.stop()
            self._drain_queue()
        if w is not None and w.status == CloneStatus.RUNNING:
            self._window.log(f"[Slot {idx + 1}] Drive removed during flash — aborting.")
            self._speed_samples.pop(idx, None)
            w.stop()
        else:
            self._window.set_slot_ready(idx, "")
            self._window.set_slot_status(idx, CloneStatus.IDLE)
            self._window.set_slot_progress(idx, 0)
            self._flash_set_status(idx, CloneStatus.IDLE)
        self._queue = [i for i in self._queue if self._drives[i] is not None]
        self._window.update_drives(self._drives, self._locked_disk_nums)
        self._window.log(f"[Slot {idx + 1}] Disk removed.")
        self._mirror_drives_to_flash()

    def _on_slot_disk_returned(self, idx: int, disk_number: int):
        """This slot's own DriveMonitor.watch_for_return() found its locked
        disk_number present again within the confirm grace period - reclaim
        it immediately, without waiting for a manual Refresh Disks click."""
        if self._locked_disk_nums.get(idx) != disk_number:
            return  # lock already superseded or expired - nothing to do
        if self._drives[idx] is not None:
            return  # already reclaimed some other way (e.g. manual refresh)
        for d in get_removable_drives():
            if d.disk_number == disk_number:
                self._reclaim_pending_slot(idx, d)
                return

    def _reclaim_pending_slot(self, idx: int, d: DriveInfo):
        """Slot `idx` was locked to d.disk_number and went missing within its
        grace period; d has just been found present again - restore it
        without requiring a fresh Confirm click. Shared by the manual-
        refresh reclaim path in _on_drives_changed() and the automatic
        watch_for_return() path above."""
        self._drives[idx] = d
        self._locked_disk_nums.pop(idx, None)
        job = self._lock_expiry_jobs.pop(idx, None)
        if job is not None:
            self._root.after_cancel(job)
        self._window.log(
            f"[Slot {idx + 1}] Reconnected within its confirm "
            "grace period — re-isolating before returning to ready."
        )
        self._window.update_drives(self._drives, self._locked_disk_nums)
        self._confirm_slot(idx)

    def _try_auto_clone(self, idx: int):
        """If auto-clone is on and this now-confirmed slot is otherwise
        eligible, start it. Shared by _confirm_slot() and the grace-period
        reclaim path in _on_drives_changed() - both represent a slot
        becoming confirmed without going through the fresh-disk settle-
        delay path that _auto_clone_delayed() handles."""
        if not self._window.multi_flash_active or not self._config.get_auto_clone():
            return
        drive = self._drives[idx]
        if drive is None or drive.disk_number in self._finished_disk_nums:
            return
        w = self._workers.get(idx)
        if w is not None and w.status == CloneStatus.RUNNING:
            return
        image = self._window.image_path
        if not image or not os.path.isfile(image):
            return
        self._window.log(f"[Auto] Slot {idx + 1} confirmed — starting clone")
        self._start_slot(idx)

    def _auto_clone_delayed(self, idx: int, disk_number: int):
        """Start an auto-clone that was scheduled AUTO_CLONE_DELAY_MS ago,
        after re-checking everything is still valid - the card may have been
        pulled, swapped, or auto-clone/the image may have changed during the
        wait."""
        self._auto_clone_pending.pop(disk_number, None)
        if not self._window.multi_flash_active or not self._config.get_auto_clone():
            return
        image = self._window.image_path
        if not image or not os.path.isfile(image):
            return
        drive = self._drives[idx]
        if drive is None or drive.disk_number != disk_number:
            return  # card was pulled or swapped during the settle delay
        if disk_number in self._finished_disk_nums:
            return
        w = self._workers.get(idx)
        if w is not None and w.status == CloneStatus.RUNNING:
            return
        if self._locked_disk_nums.get(idx) != disk_number:
            # Settled, but the operator hasn't clicked Confirm yet - whenever
            # they do, _confirm_slot() sees this delay already elapsed and
            # starts it then instead.
            self._window.log(
                f"[Auto] Slot {idx + 1} settled — waiting for Confirm before flashing"
            )
            return
        self._window.log(f"[Auto] Slot {idx + 1} settled — starting clone")
        self._start_slot(idx)

    def _confirm_slot(self, idx: int):
        """Acquire filesystem isolation before a slot becomes ready to flash."""
        if self._wsl_bridge_blocks("target isolation"):
            return
        drive = self._drives[idx]
        if drive is None:
            return
        if self._locked_disk_nums.get(idx) == drive.disk_number and self._confirmation.get(idx):
            return
        self._window.log(f"[Slot {idx + 1}] Isolating Disk {drive.disk_number} from Windows...")
        self._confirmation.request(
            idx, drive, self._window.image_path,
            lambda lease, i=idx: self._finish_confirmation(i, lease),
            lambda error, i=idx: self._confirmation_failed(i, error),
        )

    def _confirmation_failed(self, idx, error):
        self._locked_disk_nums.pop(idx, None)
        self._window.update_drives(self._drives, self._locked_disk_nums)
        self._window.log(f"[Slot {idx + 1}] Confirm failed: {error}")

    def _finish_confirmation(self, idx, lease):
        drive = self._drives[idx]
        if drive is None or drive.disk_number != lease.disk.disk_number:
            self._confirmation.release(idx)
            return
        previous = self._workers.get(idx)
        if previous is not None:
            thread = getattr(previous, "_thread", None)
            if previous.status == CloneStatus.RUNNING or (thread and thread.is_alive()):
                self._confirmation.release(idx)
                self._window.log(f"[Slot {idx + 1}] Wait for the previous flash to stop, then Confirm.")
                return
            self._workers.pop(idx)
        self._drives[idx] = replace(drive, first_letter="", all_letters=[])
        self._window.update_drives(self._drives, self._locked_disk_nums)
        self._locked_disk_nums[idx] = drive.disk_number
        expiry = self._lock_expiry_jobs.pop(idx, None)
        if expiry is not None:
            self._root.after_cancel(expiry)
        self._window.confirm_slot(idx)
        self._window.log(
            f"[Slot {idx + 1}] Confirmed — Disk {drive.disk_number} volumes locked and "
            "Windows mount points removed. Isolation stays held until removal or app exit."
        )
        self._flash_displayed_disk_nums.pop(idx, None)
        self._mirror_drives_to_flash()
        self._monitor.watch_slot(
            idx, drive.disk_number,
            on_missing=lambda i=idx: self._on_slot_disk_missing(i),
        )

        if drive.disk_number in self._auto_clone_pending:
            return  # still waiting on its own settle delay; that will start it
        # Settle delay already elapsed while awaiting confirmation (or
        # auto-clone wasn't on until just now) - this click is what
        # finally triggers the auto-clone start, if eligible.
        self._try_auto_clone(idx)

    def _expire_lock(self, idx: int, disk_number: int):
        """A locked slot's disk stayed gone for CONFIRM_LOCK_GRACE_MS -
        release the lock so a fresh Confirm is required if something shows
        up in this slot again."""
        self._lock_expiry_jobs.pop(idx, None)
        if self._locked_disk_nums.get(idx) != disk_number:
            return  # superseded already - nothing to do
        drive = self._drives[idx]
        if drive is not None and drive.disk_number == disk_number:
            return  # it came back after all
        self._locked_disk_nums.pop(idx, None)
        self._monitor.unwatch_slot(idx)  # stop polling for a disk we no longer own
        self._window.log(
            f"[Slot {idx + 1}] Confirmation expired after "
            f"{CONFIRM_LOCK_GRACE_MS // 60000} min with no disk — re-confirm required."
        )

    # ── start / stop ──────────────────────────────────────────────────────────

    def _start_slot(self, idx: int):
        if self._wsl_bridge_blocks("clone"):
            return
        if not self._window.multi_flash_active:
            self._window.log("[Guarded] Multi Flash start blocked while guarded mode is active.")
            return
        image = self._window.image_path
        if not image:
            self._window.log("[Error] No image file selected.")
            return
        if not os.path.isfile(image):
            self._window.log(f"[Error] Image not found: {image}")
            return
        if image.casefold().endswith(".iso"):
            self._window.log("[ISO] Select the ISO with Browse to prepare a USB disk image first.")
            return
        drive = self._drives[idx]
        if drive is None:
            self._window.log(f"[Error] Slot {idx + 1} has no drive.")
            return
        existing = self._workers.get(idx)
        held = self._confirmation.get(idx)
        if existing is not None and existing.status in {
            CloneStatus.DONE, CloneStatus.FAILED, CloneStatus.STOPPED,
        } and (
            (held is not None and held.active)
            or (isinstance(existing, MultiFlashNativeRestoreWorker) and existing.has_retained_locks)
        ):
            self._window.log(
                f"[Error] Slot {idx + 1} is holding its disk locked — "
                "remove it before starting another flash."
            )
            return
        if not is_disk_removable(drive.disk_number):
            self._window.log(
                f"[Error] Slot {idx + 1} (Disk {drive.disk_number}) is not a removable drive — aborted."
            )
            return
        if self._locked_disk_nums.get(idx) != drive.disk_number:
            self._window.log(
                f"[Error] Slot {idx + 1} is not confirmed — click Confirm before starting."
            )
            return
        verifier = self._verify_workers.get(idx)
        if verifier is not None and verifier.status == HashStatus.RUNNING:
            self._window.log(f"[Error] Slot {idx + 1} is currently being verified.")
            return

        max_conc = self._config.get_max_concurrent()
        if self._running_count() >= max_conc:
            if idx not in self._queue:
                self._queue.append(idx)
                self._window.set_slot_status(idx, CloneStatus.QUEUED)
                self._flash_set_status(idx, CloneStatus.QUEUED)
                self._window.log(
                    f"[Slot {idx + 1}] Queued — waiting for a free slot (max {max_conc} concurrent)"
                )
            return

        self._launch(idx)

    def _launch(self, idx: int):
        if not self._window.multi_flash_active:
            self._window.log("[Guarded] Queued Multi Flash launch blocked.")
            return
        drive = self._drives[idx]
        if drive is None:
            return
        image = self._window.image_path
        if image.casefold().endswith(".iso"):
            self._window.log("[ISO] Select the ISO with Browse to prepare a USB disk image first.")
            return
        size_bytes = drive.size_bytes
        isolation = self._confirmation.get(idx)
        if isolation is None or not isolation.active:
            self._window.log(f"[Slot {idx + 1}] Confirm again before flashing: isolation is absent.")
            return
        use_native_restore = (
            requires_native_restore(image) or self._config.get_keep_completed_disks_locked()
        )
        phase_state = {"name": "native-start" if use_native_restore else "legacy"}
        self._speed_samples[idx] = deque(maxlen=6)  # 6 points = 5 intervals

        def _on_phase(phase: str, i: int = idx):
            phase_state["name"] = phase
            self._speed_samples[i] = deque(maxlen=6)
            self._window.set_slot_phase(i, phase)
            self._window.set_slot_speed(i, "")
            self._window.set_slot_eta(i, "")
            self._flash_set_phase(i, phase)
            self._flash_set_speed(i, "")
            self._flash_set_eta(i, "")

        def _on_progress(pct: int, i: int = idx, sz: int = size_bytes):
            self._window.set_slot_progress(i, pct)
            self._flash_set_progress(i, pct)
            if pct > 0 and sz > 0 and phase_state["name"] in {"legacy", "write"}:
                samples = self._speed_samples.get(i)
                if samples is not None:
                    samples.append((time.time(), pct))
                    if len(samples) >= 2:
                        t0, p0 = samples[0]
                        t1, p1 = samples[-1]
                        dt = t1 - t0
                        if dt > 0 and p1 > p0:
                            bps = (p1 - p0) / 100.0 * sz / dt
                            spd = format_speed(bps)
                            eta = format_eta((100 - p1) / 100.0 * sz / bps)
                            self._window.set_slot_speed(i, spd)
                            self._window.set_slot_eta(i, eta)
                            self._flash_set_speed(i, spd)
                            self._flash_set_eta(i, eta)

        def _on_log(line: str, i: int = idx):
            self._window.log(f"[Slot {i + 1}] {line}")

        def _on_done(status: CloneStatus, i: int = idx):
            self._on_worker_done(i, status)

        use_pyimager = self._config.use_pyimager()
        if use_native_restore:
            worker = MultiFlashNativeRestoreWorker(
                root=self._root,
                disk_number=drive.disk_number,
                image_path=image,
                on_progress=_on_progress,
                on_log=_on_log,
                on_done=_on_done,
                on_phase=_on_phase,
                expected_size=drive.size_bytes,
                expected_serial=drive.hw_serial,
                expected_model=drive.model,
                randomize_signature=True,
                retain_volume_locks=True,
                isolation=isolation,
            )
        elif use_pyimager:
            worker = PyImagerRestoreWorker(
                root=self._root,
                disk_number=drive.disk_number,
                image_path=image,
                on_progress=_on_progress,
                on_log=_on_log,
                on_done=_on_done,
                volumes=[letter.rstrip(":") for letter in drive.all_letters],
            )
        else:
            worker = CloneWorker(
                root=self._root,
                odinc_path=self._config.get_odinc_path(),
                image_path=image,
                drive_letter=drive.target_path,  # \Device\HarddiskN\Partition0 — whole disk
                on_progress=_on_progress,
                on_log=_on_log,
                on_done=_on_done,
            )
        self._workers[idx] = worker
        self._window.set_slot_status(idx, CloneStatus.RUNNING)
        self._flash_set_status(idx, CloneStatus.RUNNING)
        engine = (
            "native verified restore"
            if use_native_restore
            else "pyimager" if use_pyimager else "ODINC"
        )
        self._window.log(
            f"[Slot {idx + 1}] Starting clone ({engine}) → {drive.target_path}  ({drive.display})"
        )
        worker.start()

    def _running_count(self) -> int:
        return sum(1 for w in self._workers.values() if w.status == CloneStatus.RUNNING)

    def _drain_queue(self):
        if not self._window.multi_flash_active:
            return
        max_conc = self._config.get_max_concurrent()
        while self._queue and self._running_count() < max_conc:
            next_idx = self._queue.pop(0)
            if self._drives[next_idx] is None:
                continue  # drive removed while queued
            self._window.log(f"[Slot {next_idx + 1}] Starting from queue")
            self._launch(next_idx)

    def _stop_slot(self, idx: int):
        if idx in self._queue:
            self._queue.remove(idx)
            self._window.log(f"[Slot {idx + 1}] Removed from queue.")
            drive = self._drives[idx]
            if drive:
                self._window.set_slot_ready(idx, drive.display)
                self._flash_set_drive(idx, drive.display)
            return
        worker = self._workers.get(idx)
        stopped = False
        if worker is not None and worker.status == CloneStatus.RUNNING:
            self._speed_samples.pop(idx, None)
            worker.stop()
            stopped = True
        verifier = self._verify_workers.get(idx)
        if verifier is not None and verifier.status == HashStatus.RUNNING:
            verifier.stop()
            stopped = True
        waiter = self._partition_waiters.pop(idx, None)
        if waiter is not None:
            waiter.stop()
            stopped = True
            self._drain_queue()
        if stopped:
            self._window.log(f"[Slot {idx + 1}] Stop requested.")

    def _start_all(self):
        if not self._window.multi_flash_active:
            return
        for i in range(NUM_SLOTS):
            if self._drives[i] is not None:
                w = self._workers.get(i)
                already_active = i in self._queue or (
                    w is not None and w.status == CloneStatus.RUNNING
                )
                if not already_active:
                    self._start_slot(i)

    def _stop_all(self):
        for i, worker in self._workers.items():
            if worker.status == CloneStatus.RUNNING:
                self._stop_slot(i)
        for verifier in self._verify_workers.values():
            if verifier.status == HashStatus.RUNNING:
                verifier.stop()
        for waiter in self._partition_waiters.values():
            waiter.stop()
        self._partition_waiters.clear()

    def _refresh_disks(self):
        """Force an immediate re-scan instead of waiting on the automatic
        2-second poll - e.g. after bringing a disk online externally via
        diskpart, or any other state change the poll hasn't caught yet.
        Always logs the full per-disk probe (debug_probe_disks()) since
        this is a manual, infrequent action - cheap to be verbose, and it's
        exactly what's needed to diagnose a "0 removable drives" report."""
        self._window.log("[Drives] Manual refresh requested.")
        for line in debug_probe_disks(removable_limit=self._config.get_max_disks()):
            self._window.log(f"[Drives]   {line}")
        self._monitor.refresh()

    def _verify_image(self):
        image = self._window.image_path
        if not image:
            self._window.log("[Error] No image file selected.")
            return
        if not os.path.isfile(image):
            self._window.log(f"[Error] Image not found: {image}")
            return
        from ui.hash_dialog import HashDialog

        self._window.log(f"[Hash] Computing hash for {os.path.basename(image)}")
        HashDialog(self._root, image)

    def _configure_hashes(self):
        image = self._window.image_path
        if not image:
            self._window.log("[Error] No image file selected.")
            return
        from ui.configure_hash_dialog import ConfigureHashDialog

        ConfigureHashDialog(self._root, image)

    def _verify_stored(self):
        image = self._window.image_path
        if not image:
            self._window.log("[Error] No image file selected.")
            return
        from ui.hash_dialog import StoredHashDialog

        self._window.log(f"[Verify] Checking stored hash for {os.path.basename(image)}")
        StoredHashDialog(self._root, image)

    def _make_image(self):
        if self._wsl_bridge_blocks("image capture"):
            return
        from ui.make_image_dialog import MakeImageDialog

        MakeImageDialog(self._root, self._config.get_odinc_path(), self._config)

    def _on_worker_done(self, idx: int, status: CloneStatus):
        # Mark disk as recently finished (only on success) so auto-clone doesn't
        # re-trigger until the card is physically removed and reinserted.
        # Failed clones remain eligible for retry on reseat.
        drive = self._drives[idx]
        worker = self._workers.get(idx)
        if isinstance(worker, MultiFlashNativeRestoreWorker) and (
            drive is None or drive.disk_number != worker._disk_number
        ):
            # Removal can precede the worker's final handoff of retained handles.
            worker.release_retained_locks()
            self._window.log(f"[Slot {idx + 1}] Flash ended after target removal.")
            self._drain_queue()
            return
        if drive is not None and status == CloneStatus.DONE:
            self._finished_disk_nums.add(drive.disk_number)
        native_verified = bool(
            isinstance(worker, MultiFlashNativeRestoreWorker)
            and worker.result is not None
            and worker.result.verified
        )
        auto_verify = self._config.get_verify_after_clone() and not native_verified
        offer_verify = status == CloneStatus.DONE and not auto_verify and not native_verified
        self._window.set_slot_status(idx, status, offer_verify=offer_verify)
        self._flash_set_status(idx, status)
        label = {
            CloneStatus.DONE: "Complete",
            CloneStatus.FAILED: "FAILED",
            CloneStatus.STOPPED: "Stopped by user",
        }.get(status, str(status))
        self._window.log(f"[Slot {idx + 1}] {label}")
        if status == CloneStatus.DONE:
            self._window.set_slot_progress(idx, 100)
            self._flash_set_progress(idx, 100)
            if native_verified:
                self._window.log(
                    f"[Slot {idx + 1}] Mandatory native read-back verification passed."
                )
                if worker.result.signature_randomized:
                    self._window.log(
                        f"[Slot {idx + 1}] Disk signature randomized under the verified lock."
                    )
                elif not worker.preserves_disk_signature:
                    self._fix_disk_signature(idx)
                if worker.has_retained_locks:
                    self._window.log(
                        f"[Slot {idx + 1}] Completed disk remains locked — pull it now."
                    )
                drain_now = True
            elif auto_verify:
                drain_now = not self._start_target_verify(idx)
            else:
                # Signature fix is deferred until a verify actually runs (see
                # _fix_disk_signature()'s ordering warning) - the operator
                # can trigger one on demand via the slot's "Verify" button
                # (see _verify_slot()), or just pull the card and skip it.
                drain_now = True
        else:
            held = self._confirmation.get(idx)
            if (held is not None and held.active) or (
                isinstance(worker, MultiFlashNativeRestoreWorker) and worker.has_retained_locks
            ):
                self._window.log(
                    f"[Slot {idx + 1}] Unverified disk remains locked — "
                    "remove it before retrying."
                )
            drain_now = True
        self._speed_samples.pop(idx, None)
        self._window.set_slot_speed(idx, "")
        self._window.set_slot_eta(idx, "")
        self._flash_set_speed(idx, "")
        self._flash_set_eta(idx, "")
        if drain_now:
            self._drain_queue()

    def _verify_slot(self, idx: int):
        """Run the normal target verification on a confirmed idle disk."""
        drive = self._drives[idx]
        if drive is None:
            self._window.log(f"[Verify] Slot {idx + 1} has no drive.")
            return
        if self._locked_disk_nums.get(idx) != drive.disk_number:
            self._window.log(
                f"[Verify] Slot {idx + 1} is not confirmed — click Confirm first."
            )
            return
        worker = self._workers.get(idx)
        if isinstance(worker, MultiFlashNativeRestoreWorker) and worker.has_retained_locks:
            self._window.log(
                f"[Verify] Slot {idx + 1} remains locked — remove it before verification."
            )
            return
        if idx in self._queue or (
            worker is not None and worker.status == CloneStatus.RUNNING
        ):
            self._window.log(f"[Verify] Slot {idx + 1} is cloning or queued.")
            return
        verifier = self._verify_workers.get(idx)
        if verifier is not None and verifier.status == HashStatus.RUNNING:
            self._window.log(f"[Verify] Slot {idx + 1} is already being verified.")
            return
        if idx in self._partition_waiters:
            self._window.log(f"[Verify] Slot {idx + 1} is waiting for its partition table.")
            return
        if not is_disk_removable(drive.disk_number):
            self._window.log(
                f"[Verify] Slot {idx + 1} (Disk {drive.disk_number}) is not removable — aborted."
            )
            return
        self._start_target_verify(idx)

    def _start_target_verify(self, idx: int) -> bool:
        if self._wsl_bridge_blocks("target verification"):
            return False
        image = self._window.image_path
        if not image:
            self._verify_failed(idx, "No image selected for target verification.")
            return False

        drive = self._drives[idx]
        if drive is None:
            self._verify_failed(idx, "Drive was removed before verification.")
            return False

        from hash_config import HashConfig

        hash_config = HashConfig()
        enabled = hash_config.get_enabled_partitions(image)
        partition_configs = [
            (part_num, cfg) for part_num, cfg in sorted(enabled.items()) if part_num > 0
        ]
        disk_cfg = enabled.get(0)
        checks: list[tuple[int, dict, int, int]] = []

        if disk_cfg is not None and partition_configs:
            self._verify_failed(
                idx,
                "Whole-disk and partition-specific hashes are both enabled. "
                "Configure only one verification scope.",
            )
            return False
        if partition_configs:
            for part_num, cfg in partition_configs:
                if not (
                    (cfg.get("sha1_enabled") and cfg.get("sha1_value"))
                    or (cfg.get("sha256_enabled") and cfg.get("sha256_value"))
                ):
                    self._verify_failed(
                        idx, f"No enabled hash values were found for partition {part_num}."
                    )
                    return False
            self._window.set_slot_verifying(idx)
            self._window.log(
                f"[Slot {idx + 1}] Waiting up to 10 seconds for the physical-disk "
                "partition table before verification."
            )
            waiter = PartitionTableWaiter(
                root=self._root,
                disk_path=drive.raw_device_path,
                on_ready=lambda partitions, i=idx, c=partition_configs: (
                    self._on_target_partitions_ready(i, c, partitions)
                ),
                on_failed=lambda reason, i=idx: self._on_target_partitions_failed(i, reason),
            )
            self._partition_waiters[idx] = waiter
            waiter.start()
            return True
        elif disk_cfg is not None:
            cfg = disk_cfg
            if not (
                (cfg.get("sha1_enabled") and cfg.get("sha1_value"))
                or (cfg.get("sha256_enabled") and cfg.get("sha256_value"))
            ):
                self._verify_failed(idx, "No disk-level hash is configured for this image.")
                return False

            region = get_image_hash_region(image)
            if region is None:
                self._verify_failed(idx, "Image header is not readable.")
                return False
            if not region.is_disk_verifiable:
                if region.compression_scheme != 0:
                    msg = f"Compressed ODIN image (scheme {region.compression_scheme}) — target disk verify not supported."
                else:
                    msg = (
                        "Used-blocks image — target disk verify not supported "
                        "(image stores packed clusters, not raw sectors)."
                    )
                self._verify_failed(idx, msg)
                return False
            checks.append((0, cfg, 0, region.size))
        else:
            self._verify_failed(
                idx, "No hashes are enabled for this image. Configure hash verification first."
            )
            return False

        return self._start_target_verify_check(idx, checks, 0)

    def _on_target_partitions_ready(self, idx: int, configs, partitions) -> None:
        self._partition_waiters.pop(idx, None)
        target_partitions = {part.number: part for part in partitions}
        checks = []
        for part_num, cfg in configs:
            target = target_partitions.get(part_num)
            if target is None:
                self._verify_failed(idx, f"Partition {part_num} was not found on the target disk.")
                self._drain_queue()
                return
            checks.append((part_num, cfg, target.offset, target.size))
        if not self._start_target_verify_check(idx, checks, 0):
            self._drain_queue()

    def _on_target_partitions_failed(self, idx: int, reason: str) -> None:
        self._partition_waiters.pop(idx, None)
        self._verify_failed(
            idx, f"Target disk partition table did not become ready: {reason}"
        )
        self._drain_queue()

    def _start_target_verify_check(
        self, idx: int, checks: list[tuple[int, dict, int, int]], check_index: int
    ) -> bool:
        drive = self._drives[idx]
        if drive is None:
            self._verify_failed(idx, "Drive was removed before verification completed.")
            return False

        part_num, cfg, offset, size = checks[check_index]
        target_label = "flashed disk" if part_num == 0 else f"target partition {part_num}"
        if check_index == 0:
            self._window.set_slot_verifying(idx)
        self._window.log(f"[Slot {idx + 1}] Verifying {target_label} hash ({size} bytes)…")

        def _on_verify_progress(pct: int, i: int = idx) -> None:
            self._window.set_slot_progress(i, pct)
            self._flash_set_progress(i, pct)

        worker = HashWorker(
            root=self._root,
            file_path=drive.raw_device_path,
            on_progress=_on_verify_progress,
            on_done=lambda status, sha256, sha1, i=idx, c=checks, n=check_index: (
                self._on_target_verify_done(i, c, n, status, sha256, sha1)
            ),
            offset=offset,
            byte_count=size,
        )
        self._verify_workers[idx] = worker
        worker.start()
        return True

    def _on_target_verify_done(
        self,
        idx: int,
        checks: list[tuple[int, dict, int, int]],
        check_index: int,
        status: HashStatus,
        sha256: str,
        sha1: str,
    ):
        self._verify_workers.pop(idx, None)
        part_num, cfg, _offset, _size = checks[check_index]
        target_label = "Target" if part_num == 0 else f"Target partition {part_num}"
        if status != HashStatus.DONE:
            self._verify_failed(idx, f"{target_label} hash failed or was cancelled.")
            self._drain_queue()
            return

        checked = False
        failed = False
        if cfg.get("sha1_enabled") and cfg.get("sha1_value"):
            checked = True
            if sha1 == cfg["sha1_value"].lower():
                self._window.log(f"[Slot {idx + 1}] {target_label} SHA-1: pass.")
            else:
                self._window.log(f"[Slot {idx + 1}] {target_label} SHA-1: MISMATCH.")
                failed = True

        if cfg.get("sha256_enabled") and cfg.get("sha256_value"):
            checked = True
            if sha256 == cfg["sha256_value"].lower():
                self._window.log(f"[Slot {idx + 1}] {target_label} SHA-256: pass.")
            else:
                self._window.log(f"[Slot {idx + 1}] {target_label} SHA-256: MISMATCH.")
                failed = True

        if not checked:
            self._verify_failed(
                idx, f"No enabled hash values were found for {target_label.lower()}."
            )
        elif failed:
            self._verify_failed(idx, f"{target_label} hash mismatch.")
        elif check_index + 1 < len(checks):
            if not self._start_target_verify_check(idx, checks, check_index + 1):
                self._drain_queue()
            return
        else:
            self._window.log(f"[Slot {idx + 1}] Target verification passed — pull card now.")
            drive = self._drives[idx]
            if drive is not None:
                self._finished_disk_nums.add(drive.disk_number)
            self._window.set_slot_status(idx, CloneStatus.DONE)
            self._flash_set_status(idx, CloneStatus.DONE)
            self._fix_disk_signature(idx)
        self._drain_queue()

    def _fix_disk_signature(self, idx: int):
        """Give the flashed disk a fresh MBR signature so Windows mounts it
        instead of treating it as a duplicate of another card cloned from
        the same master.

        Must only be called after byte-for-byte verification has passed (or
        was intentionally skipped) - see randomize_disk_signature()'s
        docstring for why the ordering matters. Never called from a failure
        path, so a real corruption is never masked by this.
        """
        drive = self._drives[idx]
        if drive is None:
            return
        try:
            randomize_disk_signature(
                drive.disk_number,
                volumes=[letter.rstrip(":") for letter in drive.all_letters],
            )
        except OSError as exc:
            self._window.log(f"[Slot {idx + 1}] Could not fix disk signature: {exc}")
            return
        self._window.log(f"[Slot {idx + 1}] Disk signature randomized — card will mount normally.")

    def _verify_failed(self, idx: int, message: str):
        self._window.log(f"[Slot {idx + 1}] [Verify] {message}")
        if self._drives[idx] is not None:
            self._window.set_slot_status(idx, CloneStatus.FAILED)
        self._flash_set_status(idx, CloneStatus.FAILED)
        if self._config.get_stop_on_verify_fail():
            self._window.log("[Verify] Stop-on-fail: halting queued/running clone work.")
            self._queue.clear()
            self._stop_all()

    def _show_flash_widget(self):
        if self._flash_widget is None or not self._flash_widget.winfo_exists():
            self._flash_widget = FlashStatusWindow(
                self._root, self._mark_pulled, on_lock_change=self._mirror_drives_to_flash
            )
            # Brand-new widget instance has no rows yet - force a full
            # render regardless of what _mirror_drives_to_flash's diff
            # cache remembers from a previous (now-destroyed) instance.
            self._flash_displayed_disk_nums.clear()
            self._mirror_drives_to_flash()
        else:
            self._flash_widget.deiconify()
            self._flash_widget.lift()

    def _on_flash_widget_toggle(self, enabled: bool):
        if enabled:
            self._show_flash_widget()
        elif self._flash_widget is not None and self._flash_widget.winfo_exists():
            self._flash_widget.withdraw()

    def _mirror_drives_to_flash(self):
        sync_flash_widget(
            self._flash_widget, self._drives, self._workers, self._flash_displayed_disk_nums
        )

    # ── flash widget pass-through helpers ─────────────────────────────────────

    def _flash_set_drive(self, idx: int, display: str):
        call_flash_widget(self._flash_widget, "set_drive", idx, display)

    def _flash_set_status(self, idx: int, status: CloneStatus):
        call_flash_widget(self._flash_widget, "set_status", idx, status)

    def _flash_set_progress(self, idx: int, pct: int):
        call_flash_widget(self._flash_widget, "set_progress", idx, pct)

    def _flash_set_phase(self, idx: int, phase: str):
        call_flash_widget(self._flash_widget, "set_phase", idx, phase)

    def _flash_set_speed(self, idx: int, speed: str):
        call_flash_widget(self._flash_widget, "set_speed", idx, speed)

    def _flash_set_eta(self, idx: int, eta: str):
        call_flash_widget(self._flash_widget, "set_eta", idx, eta)

    def _mark_pulled(self, idx: int):
        self._window.log(f"[Slot {idx + 1}] Pull acknowledged.")
        drive = self._drives[idx]
        if drive and self._flash_widget:
            self._flash_widget.set_drive(idx, drive.display)
