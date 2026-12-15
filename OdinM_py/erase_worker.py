"""Guarded per-disk erase execution and three-level disposition state."""

from __future__ import annotations

import ctypes
import json
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from confirmed_disk import _identity, isolate_disk
from erase_report import EraseReportStore
from guarded_flash_safety import (
    DiskIdentity,
    ProtectedHardwareStore,
    evaluate_inventory,
    query_windows_storage_inventory,
)
from runtime_interlock import wsl_bridge_running
from scripts import pyimager


CHUNK_BYTES = 8 << 20


class EraseLevel(StrEnum):
    CLEAR = "Clear"
    PURGE = "Purge"
    DESTROY = "Destroy"


class EraseError(RuntimeError):
    def __init__(self, message: str, *, target_may_be_changed: bool = False):
        super().__init__(message)
        self.target_may_be_changed = target_may_be_changed


@dataclass(frozen=True)
class EraseResult:
    level: EraseLevel
    status: str
    bytes_written: int
    bytes_verified: int
    report_path: Path


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def revalidate_erase_target(
    expected: DiskIdentity,
    store: ProtectedHardwareStore,
    *,
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory,
) -> DiskIdentity:
    records = store.load()
    if not records:
        raise EraseError("a nonempty protected-hardware baseline is required")
    disks = inventory_provider()
    matches = [decision for decision in evaluate_inventory(disks, records)
               if decision.disk.disk_number == expected.disk_number]
    if len(matches) != 1:
        raise EraseError("selected disk is missing or duplicated")
    decision = matches[0]
    if not decision.eligible:
        raise EraseError("selected disk is excluded: " + "; ".join(decision.reasons))
    if _identity(decision.disk) != _identity(expected):
        raise EraseError("selected disk identity or classification changed")
    return decision.disk


def _flush(target: Any) -> None:
    if os.name != "nt" or not ctypes.windll.kernel32.FlushFileBuffers(target.h):
        raise OSError("FlushFileBuffers failed")


def _new_report(disk: DiskIdentity, level: EraseLevel, operator: str) -> dict[str, Any]:
    target = asdict(disk)
    target["stable_key"] = disk.stable_key
    target["descriptor_key"] = disk.descriptor_key
    return {
        "schema_version": 1,
        "attempt_id": str(uuid.uuid4()),
        "started_utc": _utc_now(),
        "completed_utc": None,
        "operator": operator.strip(),
        "level": level.value,
        "target": target,
        "method": "single-pass zero overwrite" if level == EraseLevel.CLEAR else "pending",
        "status": "authorized",
        "bytes_written": 0,
        "bytes_verified": 0,
        "detail": "",
    }


def run_clear(
    expected: DiskIdentity,
    store: ProtectedHardwareStore,
    reports: EraseReportStore,
    *,
    confirmed_disk_number: int,
    operator: str,
    should_cancel: Callable[[], bool],
    on_progress: Callable[[str, int, int], None] = lambda *_: None,
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory,
    isolate_provider: Callable[..., Any] = isolate_disk,
    disk_factory: Callable[..., Any] = pyimager.Win32Disk,
    flush_provider: Callable[[Any], None] = _flush,
    bridge_probe: Callable[[], bool] = wsl_bridge_running,
) -> EraseResult:
    if confirmed_disk_number != expected.disk_number:
        raise EraseError("typed disk number does not match the selected disk")
    if not operator.strip():
        raise EraseError("operator name is required")
    if bridge_probe():
        raise EraseError("close WSL Bridge before an erase operation")
    current = revalidate_erase_target(expected, store, inventory_provider=inventory_provider)
    reports.ensure_safe(current)
    report = _new_report(current, EraseLevel.CLEAR, operator)
    report_path = reports.save(current, report)
    lease = None
    write_attempted = False
    try:
        if should_cancel():
            report["status"] = "cancelled_before_change"
        else:
            def target_provider(number, _image_path, _store, **_ignored):
                if number != expected.disk_number:
                    raise EraseError("selected disk number changed")
                return revalidate_erase_target(
                    expected, store, inventory_provider=inventory_provider,
                )

            lease = isolate_provider(
                current, "", allow_fixed=True, target_provider=target_provider,
            )
            current = revalidate_erase_target(
                expected, store, inventory_provider=inventory_provider,
            )
            lease.validate(current)
            report["status"] = "in_progress_or_interrupted"
            reports.save(current, report)
            with disk_factory(current.raw_device_path, write=True) as target:
                if target.size != current.size_bytes or target.size <= 0:
                    raise EraseError("target capacity changed before write access")
                sector = target.sector_size
                if sector <= 0 or target.size % sector:
                    raise EraseError("target capacity is not sector-aligned")
                chunk_size = max(sector, CHUNK_BYTES // sector * sector)
                zeros = bytes(chunk_size)
                target.seek(0)
                while report["bytes_written"] < target.size:
                    if should_cancel():
                        break
                    block = zeros[:min(chunk_size, target.size - report["bytes_written"])]
                    write_attempted = True
                    count = target.write(block)
                    if count != len(block):
                        raise EraseError("short target write", target_may_be_changed=True)
                    report["bytes_written"] += count
                    on_progress("write", report["bytes_written"], target.size)
                if write_attempted:
                    flush_provider(target)
            if should_cancel():
                report["status"] = (
                    "partial_or_unverified" if write_attempted else "cancelled_before_change"
                )
            else:
                current = revalidate_erase_target(
                    expected, store, inventory_provider=inventory_provider,
                )
                lease.validate(current)
                with disk_factory(current.raw_device_path) as target:
                    if target.size != current.size_bytes:
                        raise EraseError("target capacity changed before verification", target_may_be_changed=True)
                    target.seek(0)
                    while report["bytes_verified"] < target.size:
                        if should_cancel():
                            break
                        count = min(CHUNK_BYTES, target.size - report["bytes_verified"])
                        block = target.read(count)
                        if len(block) != count or any(block):
                            raise EraseError("target read-back mismatch", target_may_be_changed=True)
                        report["bytes_verified"] += count
                        on_progress("verify", report["bytes_verified"], target.size)
                report["status"] = (
                    "partial_or_unverified" if should_cancel() else "completed_clear"
                )
                if report["status"] == "completed_clear":
                    report["detail"] = (
                        "All user-addressable bytes read back as zero. "
                        "This does not establish that flash spare or remapped cells were purged."
                    )
    except Exception as exc:
        report["status"] = "partial_or_unknown" if write_attempted else "failed_before_change"
        report["detail"] = f"{type(exc).__name__}: {exc}"
        report["completed_utc"] = _utc_now()
        reports.save(expected, report)
        raise EraseError(report["detail"], target_may_be_changed=write_attempted) from exc
    finally:
        if lease is not None:
            lease.close()
    report["completed_utc"] = _utc_now()
    report_path = reports.save(expected, report)
    return EraseResult(
        EraseLevel.CLEAR, report["status"], report["bytes_written"],
        report["bytes_verified"], report_path,
    )


def prepare_destroy(
    expected: DiskIdentity,
    store: ProtectedHardwareStore,
    reports: EraseReportStore,
    *,
    confirmed_disk_number: int,
    operator: str,
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory,
) -> EraseResult:
    if confirmed_disk_number != expected.disk_number or not operator.strip():
        raise EraseError("disk-number confirmation and operator name are required")
    current = revalidate_erase_target(expected, store, inventory_provider=inventory_provider)
    report = _new_report(current, EraseLevel.DESTROY, operator)
    report["status"] = "pending_physical_destruction"
    report["detail"] = "Media was identified and authorized; physical destruction is not yet evidenced."
    path = reports.save(current, report)
    return EraseResult(EraseLevel.DESTROY, report["status"], 0, 0, path)


def attest_destroy(
    disk: DiskIdentity,
    reports: EraseReportStore,
    report_path: Path,
    *,
    operator: str,
    evidence: str,
) -> EraseResult:
    if not operator.strip() or not evidence.strip():
        raise EraseError("operator and physical-destruction evidence are required")
    reports.ensure_safe(disk)
    if report_path.parent.resolve() != reports.root.resolve():
        raise EraseError("destruction report is outside the report directory")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EraseError(f"cannot read pending destruction record: {exc}") from exc
    if (report.get("level") != EraseLevel.DESTROY.value
            or report.get("status") != "pending_physical_destruction"
            or report.get("target", {}).get("stable_key") != disk.stable_key
            or report.get("target", {}).get("descriptor_key") != disk.descriptor_key
            or report.get("target", {}).get("disk_number") != disk.disk_number):
        raise EraseError("pending destruction record does not match this target")
    report["status"] = "operator_attested_destroyed"
    report["completed_utc"] = _utc_now()
    report["attested_by"] = operator.strip()
    report["evidence_reference"] = evidence.strip()
    report["detail"] = "Physical destruction was attested by the operator; the app did not perform it."
    path = reports.save(disk, report)
    return EraseResult(EraseLevel.DESTROY, report["status"], 0, 0, path)


class EraseWorker:
    def __init__(self, root, disk, store, reports, level, operator, confirmed_disk_number,
                 on_progress, on_done):
        self.root = root
        self.disk = disk
        self.store = store
        self.reports = reports
        self.level = level
        self.operator = operator
        self.confirmed_disk_number = confirmed_disk_number
        self.on_progress = on_progress
        self.on_done = on_done
        self.cancel = threading.Event()
        self.thread: threading.Thread | None = None
        self.result: EraseResult | None = None
        self.error: Exception | None = None

    def start(self) -> None:
        if self.thread is not None:
            raise RuntimeError("erase worker already started")
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.cancel.set()

    def join(self) -> None:
        if self.thread is not None:
            self.thread.join()

    def _run(self) -> None:
        try:
            if self.level == EraseLevel.CLEAR:
                self.result = run_clear(
                    self.disk, self.store, self.reports,
                    confirmed_disk_number=self.confirmed_disk_number,
                    operator=self.operator, should_cancel=self.cancel.is_set,
                    on_progress=lambda phase, done, total: self.root.after(
                        0, self.on_progress, phase, done, total,
                    ),
                )
            elif self.level == EraseLevel.DESTROY:
                if self.cancel.is_set():
                    raise EraseError("cancelled before destruction record")
                self.result = prepare_destroy(
                    self.disk, self.store, self.reports,
                    confirmed_disk_number=self.confirmed_disk_number, operator=self.operator,
                )
            else:
                raise EraseError(
                    "Purge is unavailable until a device-specific sanitize backend "
                    "and completion check are validated"
                )
        except Exception as exc:
            self.error = exc
        self.root.after(0, self.on_done, self.result, self.error)
