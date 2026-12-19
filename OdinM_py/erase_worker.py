"""Guarded per-disk erase execution and three-level disposition state."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from confirmed_disk import _identity, isolate_disk
from erase_report import EraseReportError, EraseReportStore
from guarded_flash_safety import (
    DiskIdentity,
    ProtectedHardwareStore,
    evaluate_inventory,
    query_windows_storage_inventory,
)
from runtime_interlock import wsl_bridge_running
from scripts import pyimager
from used_block_source_session import _find_disk, _set_offline, _windows_disks


CHUNK_BYTES = 8 << 20
SMARTCTL_EXE = Path(r"C:\Program Files\smartmontools\bin\smartctl.exe")
EMBEDDED_CDI_HEADER_REFERENCE = "Embedded CrystalDiskInfo Header in Clear report JSON"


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


@dataclass(frozen=True)
class EraseMediaIdentity:
    model: str
    serial: str
    firmware: str
    size_bytes: int


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def is_cfast_reader(disk: DiskIdentity) -> bool:
    return disk.bus_name.casefold() == "usb" and "cfast sddr-299" in disk.model.casefold()


def identify_cfast_media(disk: DiskIdentity) -> EraseMediaIdentity:
    if not is_cfast_reader(disk):
        raise EraseError("ATA card identification is limited to the validated CFast reader")
    if not SMARTCTL_EXE.is_file():
        raise EraseError("smartctl is unavailable; CFast media identity cannot be verified")
    try:
        completed = subprocess.run(
            [str(SMARTCTL_EXE), "--json", "-i", "-d", "sat", f"/dev/pd{disk.disk_number}"],
            capture_output=True, text=True, timeout=15, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        data = json.loads(completed.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise EraseError(f"CFast ATA identification failed: {exc}") from exc
    if not isinstance(data, dict):
        raise EraseError("CFast ATA identification returned an invalid response")
    smartctl_status = data.get("smartctl")
    capacity_data = data.get("user_capacity")
    if not isinstance(smartctl_status, dict) or not isinstance(capacity_data, dict):
        raise EraseError("CFast ATA identification is incomplete")
    if completed.returncode != 0 or smartctl_status.get("exit_status") != 0:
        raise EraseError("CFast ATA identification did not complete successfully")
    model = data.get("model_name")
    serial = data.get("serial_number")
    firmware = data.get("firmware_version")
    capacity = capacity_data.get("bytes")
    if (not all(isinstance(value, str) and value.strip() for value in (
        model, serial, firmware,
    )) or not isinstance(capacity, int) or capacity <= 0
            or capacity != disk.size_bytes or set(serial.strip()) == {"0"}):
        raise EraseError("CFast ATA identity is incomplete or capacity differs from Windows")
    return EraseMediaIdentity(model.strip(), serial.strip(), firmware.strip(), capacity)


def revalidate_erase_target(
    expected: DiskIdentity,
    store: ProtectedHardwareStore,
    *,
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory,
    expected_media_identity: EraseMediaIdentity | None = None,
    media_probe: Callable[[DiskIdentity], EraseMediaIdentity] = identify_cfast_media,
    allow_volume_changes: bool = False,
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
    card_identity_pinned = is_cfast_reader(decision.disk) and expected_media_identity is not None
    comparison = (replace(decision.disk, mounted_volumes=expected.mounted_volumes)
                  if allow_volume_changes and card_identity_pinned else decision.disk)
    if _identity(comparison) != _identity(expected):
        raise EraseError("selected disk identity or classification changed")
    if is_cfast_reader(decision.disk):
        if expected_media_identity is None:
            raise EraseError("CFast card identity must be selected and verified")
        actual_media = media_probe(decision.disk)
        if actual_media != expected_media_identity:
            raise EraseError("inserted CFast card identity changed")
    elif expected_media_identity is not None:
        raise EraseError("selected media identity no longer matches a CFast reader")
    return decision.disk


class ClearDiskPreparation:
    """Keep Windows ownership state for a guarded physical Clear attempt."""

    def __init__(self, disk: DiskIdentity, revalidate: Callable[..., DiskIdentity],
                 report: dict[str, Any], *,
                 inventory: Callable[[], list[dict]] = _windows_disks,
                 transition: Callable[[dict, bool], None] = _set_offline):
        self.disk = disk
        self.revalidate = revalidate
        self.inventory = inventory
        self.transition = transition
        self.required = not disk.removable or is_cfast_reader(disk)
        self.identity = None
        self.attempted = False
        self.prepared = False
        self.original_offline = None
        self.record = report.setdefault("disk_preparation", {
            "offline_required": self.required,
            "original_offline": None,
            "preparation": "not_started",
            "restoration": "not_needed",
        })

    def _state(self) -> dict:
        rows = self.inventory()
        matches = [row for row in rows if row.get("number") == self.disk.disk_number
                   and row.get("size") == self.disk.size_bytes
                   and str(row.get("unique", "")).casefold() == self.disk.unique_id.casefold()
                   and row.get("bus") == self.disk.bus_type and row.get("pnp")]
        if len(matches) != 1:
            raise EraseError("Windows disk state identity is missing or ambiguous")
        row = matches[0]
        if row.get("system") or row.get("boot"):
            raise EraseError("Windows identifies the target as protected system storage")
        if self.identity is not None:
            row = _find_disk(self.identity, rows)
            if row["number"] != self.disk.disk_number or row["bus"] != self.disk.bus_type:
                raise EraseError("Windows disk state identity changed")
        return row

    def prepare(self) -> None:
        if not self.required:
            self.record["preparation"] = "offline_not_required_for_removable_media"
            return
        self.revalidate()
        row = self._state()
        self.identity = {key: row[key] for key in ("pnp", "unique", "size")}
        self.original_offline = bool(row["offline"])
        self.record["original_offline"] = self.original_offline
        self.record["preparation"] = "already_offline" if self.original_offline else "offline_attempted"
        if not self.original_offline:
            self.attempted = True
            self.transition(self.identity, True)
        if not self._state()["offline"]:
            raise EraseError("Windows did not verify the target offline")
        self.revalidate(allow_volume_changes=True)
        self.prepared = True
        self.record["preparation"] = "verified_offline"

    def verify(self) -> None:
        if self.required:
            if not self.prepared or not self._state()["offline"]:
                raise EraseError("target is not verified offline before raw disk access")
            self.revalidate(allow_volume_changes=True)

    def restore(self) -> None:
        if not self.required or self.identity is None:
            return
        try:
            self.revalidate(allow_volume_changes=True)
            row = self._state()
            if self.prepared and not row["offline"]:
                raise EraseError("target lost its verified offline state during Clear")
            if self.attempted and not self.original_offline and row["offline"]:
                self.record["restoration"] = "online_attempted"
                self.transition(self.identity, False)
            row = self._state()
            self.revalidate(allow_volume_changes=True)
            if bool(row["offline"]) != self.original_offline:
                raise EraseError("Windows did not verify the original disk offline state")
            self.record["restoration"] = "verified_original_state"
        except Exception as exc:
            self.record["restoration"] = "failed_or_indeterminate"
            self.record["restoration_error"] = f"{type(exc).__name__}: {exc}"
            raise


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
    media_label: str,
    label_evidence_reference: str = "",
    associated_smart_card_identity: str = "",
    should_cancel: Callable[[], bool],
    on_progress: Callable[[str, int, int], None] = lambda *_: None,
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory,
    isolate_provider: Callable[..., Any] = isolate_disk,
    disk_factory: Callable[..., Any] = pyimager.Win32Disk,
    flush_provider: Callable[[Any], None] = _flush,
    bridge_probe: Callable[[], bool] = wsl_bridge_running,
    expected_media_identity: EraseMediaIdentity | None = None,
    media_probe: Callable[[DiskIdentity], EraseMediaIdentity] = identify_cfast_media,
    retry_wait: Callable[[float], None] = time.sleep,
    preparation_factory: Callable[..., Any] = ClearDiskPreparation,
) -> EraseResult:
    if confirmed_disk_number != expected.disk_number:
        raise EraseError("typed disk number does not match the selected disk")
    if not operator.strip():
        raise EraseError("operator name is required")
    if not media_label.strip():
        raise EraseError("operator-recorded media contents or label is required before Clear")
    if bridge_probe():
        raise EraseError("close WSL Bridge before an erase operation")
    current = revalidate_erase_target(
        expected, store, inventory_provider=inventory_provider,
        expected_media_identity=expected_media_identity, media_probe=media_probe,
    )
    reports.ensure_safe(current)
    report = _new_report(current, EraseLevel.CLEAR, operator)
    report["media_label"] = {
        "text": media_label.strip(),
        "evidence_reference": label_evidence_reference.strip() or None,
        "recorded_utc": _utc_now(),
    }
    report["associated_smart_card"] = {
        "identity": associated_smart_card_identity.strip() or None,
        "destruction_status": "not_attested",
    }
    if expected_media_identity is not None:
        report["target"]["media_identity"] = asdict(expected_media_identity)
    report["disk_preparation"] = {
        "offline_required": not current.removable or is_cfast_reader(current),
        "original_offline": None,
        "preparation": "not_started",
        "restoration": "not_needed",
    }
    report_path = reports.save(current, report)
    lease = None
    preparation = None
    write_attempted = False
    restoration_failed = False
    failure = None
    try:
        if should_cancel():
            report["status"] = "cancelled_before_change"
        else:
            def target_provider_check(*, allow_volume_changes=False):
                return revalidate_erase_target(
                    expected, store, inventory_provider=inventory_provider,
                    expected_media_identity=expected_media_identity, media_probe=media_probe,
                    allow_volume_changes=allow_volume_changes,
                )

            def target_provider(number, _image_path, _store, **_ignored):
                if number != expected.disk_number:
                    raise EraseError("selected disk number changed")
                return target_provider_check(
                    allow_volume_changes=bool(preparation and preparation.prepared)
                )

            def validate_lease(disk):
                comparison = (replace(disk, mounted_volumes=lease.disk.mounted_volumes)
                              if preparation.required and preparation.prepared
                              and expected_media_identity is not None
                              and is_cfast_reader(disk)
                              and hasattr(lease, "disk") else disk)
                lease.validate(comparison)

            preparation = preparation_factory(current, target_provider_check, report)
            lease = isolate_provider(
                current, "", allow_fixed=True, target_provider=target_provider,
            )
            preparation.prepare()
            current = revalidate_erase_target(
                expected, store, inventory_provider=inventory_provider,
                expected_media_identity=expected_media_identity, media_probe=media_probe,
                allow_volume_changes=preparation.prepared,
            )
            validate_lease(current)
            report["status"] = "in_progress_or_interrupted"
            reports.save(current, report)
            cancelled_during_preparation = preparation.required and should_cancel()
            for attempt in range(2):
                if cancelled_during_preparation or (attempt and should_cancel()):
                    break
                if attempt:
                    current = revalidate_erase_target(
                        expected, store, inventory_provider=inventory_provider,
                        expected_media_identity=expected_media_identity, media_probe=media_probe,
                        allow_volume_changes=preparation.prepared,
                    )
                    lease = isolate_provider(
                        current, "", allow_fixed=True, target_provider=target_provider,
                    )
                    current = revalidate_erase_target(
                        expected, store, inventory_provider=inventory_provider,
                        expected_media_identity=expected_media_identity, media_probe=media_probe,
                        allow_volume_changes=preparation.prepared,
                    )
                    validate_lease(current)
                preparation.verify()
                first_write_not_ready = False
                with disk_factory(current.raw_device_path, write=True) as target:
                    if target.size != current.size_bytes or target.size <= 0:
                        raise EraseError("target capacity changed before write access")
                    if expected_media_identity is not None:
                        revalidate_erase_target(
                            expected, store, inventory_provider=inventory_provider,
                            expected_media_identity=expected_media_identity, media_probe=media_probe,
                            allow_volume_changes=preparation.prepared,
                        )
                    sector = target.sector_size
                    if sector <= 0 or target.size % sector:
                        raise EraseError("target capacity is not sector-aligned")
                    try:
                        adapter_limit = target.adapter_max_transfer_bytes
                    except (AttributeError, OSError) as exc:
                        if is_cfast_reader(current):
                            raise EraseError("CFast adapter transfer limit cannot be verified") from exc
                        adapter_limit = CHUNK_BYTES
                    if not isinstance(adapter_limit, int) or adapter_limit < sector:
                        raise EraseError("storage adapter transfer limit is smaller than a sector")
                    chunk_size = min(CHUNK_BYTES, adapter_limit) // sector * sector
                    report["transfer_bytes"] = chunk_size
                    zeros = bytes(chunk_size)
                    target.seek(0)
                    while report["bytes_written"] < target.size:
                        if should_cancel():
                            break
                        block = zeros[:min(chunk_size, target.size - report["bytes_written"])]
                        write_attempted = True
                        try:
                            count = target.write(block)
                        except OSError as exc:
                            if (is_cfast_reader(current) and attempt == 0
                                    and report["bytes_written"] == 0
                                    and getattr(exc, "winerror", None) == 21):
                                report.setdefault("write_retries", []).append({
                                    "error": str(exc), "offset": 0, "occurred_utc": _utc_now(),
                                })
                                first_write_not_ready = True
                                break
                            raise
                        if count != len(block):
                            raise EraseError("short target write", target_may_be_changed=True)
                        report["bytes_written"] += count
                        on_progress("write", report["bytes_written"], target.size)
                    if write_attempted and not first_write_not_ready:
                        flush_provider(target)
                if not first_write_not_ready:
                    break
                reports.save(current, report)
                lease.close()
                lease = None
                retry_wait(1.0)
            if should_cancel():
                report["status"] = (
                    "partial_or_unverified" if write_attempted else "cancelled_before_change"
                )
            else:
                current = revalidate_erase_target(
                    expected, store, inventory_provider=inventory_provider,
                    expected_media_identity=expected_media_identity, media_probe=media_probe,
                    allow_volume_changes=preparation.prepared,
                )
                validate_lease(current)
                preparation.verify()
                with disk_factory(current.raw_device_path) as target:
                    if target.size != current.size_bytes:
                        raise EraseError("target capacity changed before verification", target_may_be_changed=True)
                    target.seek(0)
                    while report["bytes_verified"] < target.size:
                        if should_cancel():
                            break
                        count = min(chunk_size, target.size - report["bytes_verified"])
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
        failure = exc
        report["status"] = "partial_or_unknown" if write_attempted else "failed_before_change"
        report["detail"] = f"{type(exc).__name__}: {exc}"
    finally:
        if lease is not None:
            try:
                lease.close()
            except Exception as exc:
                failure = failure or exc
                restoration_failed = True
                report["status"] = "partial_or_unknown"
                report["detail"] = (report["detail"] + "; " if report["detail"] else "") + (
                    f"volume isolation cleanup failed: {type(exc).__name__}: {exc}")
        if preparation is not None:
            try:
                preparation.restore()
            except Exception as exc:
                failure = failure or exc
                restoration_failed = True
                report["status"] = "partial_or_unknown"
                report["detail"] = (report["detail"] + "; " if report["detail"] else "") + (
                    f"disk state restoration failed: {type(exc).__name__}: {exc}")
        report["completed_utc"] = _utc_now()
        report_path = reports.save(expected, report)
    if failure is not None:
        raise EraseError(
            f"{report['detail']} (report: {report_path})",
            target_may_be_changed=write_attempted or restoration_failed,
        ) from failure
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
    clear_report_path: Path | None = None,
    continuity_confirmed: bool = False,
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory,
    expected_media_identity: EraseMediaIdentity | None = None,
    media_probe: Callable[[DiskIdentity], EraseMediaIdentity] = identify_cfast_media,
) -> EraseResult:
    if confirmed_disk_number != expected.disk_number or not operator.strip():
        raise EraseError("disk-number confirmation and operator name are required")
    if not continuity_confirmed:
        raise EraseError("operator must confirm the disk was not reused after Clear")
    current = revalidate_erase_target(
        expected, store, inventory_provider=inventory_provider,
        expected_media_identity=expected_media_identity, media_probe=media_probe,
    )
    clear = verified_clear_report(current, reports, clear_report_path, expected_media_identity)
    report = _new_report(current, EraseLevel.DESTROY, operator)
    if expected_media_identity is not None:
        report["target"]["media_identity"] = asdict(expected_media_identity)
    report["status"] = "pending_physical_destruction"
    clear["no_reuse_since_clear_attested_by"] = operator.strip()
    clear["continuity_attested_utc"] = _utc_now()
    report["clear_before_destroy"] = clear
    report["media_label"] = clear.pop("media_label")
    report["associated_smart_card"] = clear.pop("associated_smart_card")
    report["detail"] = "Verified Clear is linked; physical destruction is not yet evidenced."
    path = reports.save(current, report)
    return EraseResult(EraseLevel.DESTROY, report["status"], 0, 0, path)


def verified_clear_report(
    disk: DiskIdentity, reports: EraseReportStore, path: Path | None,
    expected_media_identity: EraseMediaIdentity | None = None,
) -> dict[str, Any]:
    if path is None:
        raise EraseError("a completed Clear report is required before connected-media Destroy")
    try:
        clear = reports.load(path)
    except EraseReportError as exc:
        raise EraseError(f"cannot validate Clear report: {exc}") from exc
    target = clear.get("target", {})
    if (not isinstance(target, dict)
            or clear.get("level") != EraseLevel.CLEAR.value
            or clear.get("status") != "completed_clear"
            or not clear.get("completed_utc")
            or target.get("stable_key") != disk.stable_key
            or target.get("descriptor_key") != disk.descriptor_key
            or target.get("disk_number") != disk.disk_number
            or target.get("size_bytes") != disk.size_bytes
            or (target.get("media_identity") != asdict(expected_media_identity)
                if expected_media_identity is not None else target.get("media_identity") is not None)
            or clear.get("bytes_written") != disk.size_bytes
            or clear.get("bytes_verified") != disk.size_bytes):
        raise EraseError("Clear report is incomplete or belongs to a different disk")
    return {
        "status": "completed_clear", "attempt_id": clear["attempt_id"],
        "report_path": str(path.resolve()), "completed_utc": clear["completed_utc"],
        "bytes_verified": clear["bytes_verified"],
        "media_label": clear.get("media_label"),
        "associated_smart_card": clear.get("associated_smart_card"),
    }


def prepare_unattached_destroy(
    reports: EraseReportStore, *, operator: str, description: str,
    identifier: str, clear_exception: str,
) -> EraseResult:
    if not all(value.strip() for value in (operator, description, identifier, clear_exception)):
        raise EraseError("operator, media description, identifier, and Clear exception are required")
    report = {
        "schema_version": 1, "attempt_id": str(uuid.uuid4()),
        "started_utc": _utc_now(), "completed_utc": None,
        "operator": operator.strip(), "level": EraseLevel.DESTROY.value,
        "target": {"kind": "unattached_media", "description": description.strip(),
                   "identifier": identifier.strip()},
        "method": "pending", "status": "pending_physical_destruction",
        "clear_before_destroy": {"status": "not_performed", "reason": clear_exception.strip()},
        "bytes_written": 0, "bytes_verified": 0,
        "detail": "Clear exception recorded; physical destruction is not yet evidenced.",
    }
    path = reports.save_unattached(report)
    return EraseResult(EraseLevel.DESTROY, report["status"], 0, 0, path)


FAILED_CLEAR_STATUSES = frozenset({
    "failed_before_change", "partial_or_unknown", "partial_or_unverified",
})


def failed_clear_report(
    reports: EraseReportStore, path: Path,
) -> tuple[DiskIdentity, dict[str, Any]]:
    try:
        report = reports.load(path)
    except EraseReportError as exc:
        raise EraseError(f"cannot read failed Clear report: {exc}") from exc
    target = report.get("target")
    if (report.get("level") != EraseLevel.CLEAR.value
            or report.get("status") not in FAILED_CLEAR_STATUSES
            or not isinstance(target, dict)):
        raise EraseError("selected report is not a failed Clear attempt")
    try:
        disk = DiskIdentity(**{
            key: value for key, value in target.items()
            if key in DiskIdentity.__dataclass_fields__
        })
    except (TypeError, ValueError) as exc:
        raise EraseError("failed Clear report has invalid target identity") from exc
    if (not disk.stable_key or disk.system_reasons or not disk.classification_complete
            or target.get("stable_key") != disk.stable_key
            or target.get("descriptor_key") != disk.descriptor_key):
        raise EraseError("failed Clear report target identity is incomplete or protected")
    return disk, report


def record_clear_health_review(
    reports: EraseReportStore, clear_report_path: Path, *, operator: str,
    observed_identity: str, health_status: str, reallocated_raw: str,
    evidence_reference: str, identity_match_attested: bool, notes: str = "",
    header_lines: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    if not all(value.strip() for value in (operator, observed_identity, evidence_reference)):
        raise EraseError("operator, observed drive identity, and CrystalDiskInfo reference are required")
    if health_status not in {"Good", "Caution", "Bad", "Unknown"}:
        raise EraseError("CrystalDiskInfo health must be Good, Caution, Bad, or Unknown")
    if not identity_match_attested:
        raise EraseError("operator must match the CrystalDiskInfo drive to this Clear report")
    if evidence_reference.strip() == EMBEDDED_CDI_HEADER_REFERENCE and not header_lines:
        raise EraseError("embedded CrystalDiskInfo Header is missing")
    if header_lines is not None and (
        not isinstance(header_lines, tuple) or not 3 <= len(header_lines) <= 100
        or any(not isinstance(line, str) for line in header_lines)
        or sum(len(line) for line in header_lines) > 20_000
    ):
        raise EraseError("CrystalDiskInfo Header is invalid or too large")
    raw = reallocated_raw.strip().removeprefix("0x")
    if raw and (len(raw) > 16 or any(character not in "0123456789abcdefABCDEF" for character in raw)):
        raise EraseError("SMART 05 raw value must be hexadecimal")
    try:
        report = reports.load(clear_report_path)
    except EraseReportError as exc:
        raise EraseError(f"cannot read Clear report: {exc}") from exc
    target = report.get("target")
    if report.get("level") != EraseLevel.CLEAR.value or not isinstance(target, dict):
        raise EraseError("selected record is not a Clear report")
    try:
        disk = DiskIdentity(**{
            key: value for key, value in target.items()
            if key in DiskIdentity.__dataclass_fields__
        })
    except (TypeError, ValueError) as exc:
        raise EraseError("Clear report has invalid target identity") from exc
    if (not disk.stable_key or target.get("stable_key") != disk.stable_key
            or target.get("descriptor_key") != disk.descriptor_key):
        raise EraseError("Clear report target identity is incomplete")
    card = target.get("media_identity")
    if isinstance(card, dict):
        serial = card.get("serial")
        if not isinstance(serial, str) or serial.casefold() not in observed_identity.casefold():
            raise EraseError("CrystalDiskInfo identity does not include the recorded CFast serial")
    if header_lines is not None:
        expected_model = card.get("model") if isinstance(card, dict) else disk.model
        expected_serial = card.get("serial") if isinstance(card, dict) else disk.serial
        header_fields = {
            label.strip(): value.strip()
            for line in header_lines if ":" in line
            for label, value in [line.split(":", 1)]
        }
        if (header_fields.get("Model", "").casefold() != str(expected_model).casefold()
                or header_fields.get("Serial Number", "").casefold()
                != str(expected_serial).casefold()
                or header_fields.get("Health Status", "").split(" ", 1)[0].casefold()
                != health_status.casefold()):
            raise EraseError("CrystalDiskInfo Header differs from the Clear target or health result")
    if health_status in {"Caution", "Bad"} or (raw and int(raw, 16) > 0):
        recommendation = "destroy_recommended_for_health_review"
    elif health_status == "Good" and raw:
        recommendation = "no_reported_health_trigger"
    else:
        recommendation = "health_inconclusive"
    review = {
        "source": ("operator-pasted CrystalDiskInfo report" if header_lines is not None
                   else "operator-entered CrystalDiskInfo result"),
        "reviewed_utc": _utc_now(), "operator": operator.strip(),
        "observed_identity": observed_identity.strip(),
        "identity_match_attested": True,
        "health_status": health_status,
        "smart_05_raw_hex": raw.upper() if raw else None,
        "evidence_reference": evidence_reference.strip(), "notes": notes.strip(),
        "recommendation": recommendation,
        "sanitization_level_unchanged": True,
    }
    if header_lines is not None:
        review["Header"] = list(header_lines)
    report.setdefault("health_reviews", []).append(review)
    reports.save(disk, report)
    return review


def record_associated_smart_card_outcome(
    reports: EraseReportStore, clear_report_path: Path, *, operator: str,
    printed_identity: str, status: str, evidence_reference: str,
) -> dict[str, Any]:
    if not operator.strip():
        raise EraseError("operator name is required for smart card outcome")
    if status not in {"Destroyed", "Not destroyed", "Unknown", "Not applicable"}:
        raise EraseError("smart card outcome is invalid")
    try:
        report = reports.load(clear_report_path)
    except EraseReportError as exc:
        raise EraseError(f"cannot read Clear report: {exc}") from exc
    target = report.get("target")
    if (report.get("level") != EraseLevel.CLEAR.value or not report.get("completed_utc")
            or not isinstance(target, dict)):
        raise EraseError("selected record is not a finished Clear attempt")
    try:
        disk = DiskIdentity(**{
            key: value for key, value in target.items()
            if key in DiskIdentity.__dataclass_fields__
        })
    except (TypeError, ValueError) as exc:
        raise EraseError("Clear report has invalid target identity") from exc
    if (not disk.stable_key or target.get("stable_key") != disk.stable_key
            or target.get("descriptor_key") != disk.descriptor_key):
        raise EraseError("Clear report target identity is incomplete")
    previous = report.get("associated_smart_card")
    linked_id = previous.get("identity") if isinstance(previous, dict) else None
    entered_id = printed_identity.strip()
    if linked_id and entered_id and entered_id != linked_id:
        raise EraseError("smart card game ID differs from the linked Clear record")
    identity = linked_id or entered_id or None
    if status == "Not applicable" and identity:
        raise EraseError("a linked smart card cannot be marked not applicable")
    if status == "Destroyed" and (not identity or not evidence_reference.strip()):
        raise EraseError("smart card destruction needs a printed ID and its own evidence reference")
    if isinstance(previous, dict) and previous.get("destruction_status") == "Destroyed":
        raise EraseError("smart card destruction is already attested in this Clear record")
    outcome = {
        "identity": identity, "destruction_status": status,
        "destruction_evidence_reference": evidence_reference.strip() or None,
        "recorded_by": operator.strip(), "recorded_utc": _utc_now(),
        "source": "operator attestation",
    }
    report["associated_smart_card"] = outcome
    report.setdefault("smart_card_outcomes", []).append(outcome)
    reports.save(disk, report)
    return outcome


def prepare_failed_clear_destroy(
    reports: EraseReportStore, *, operator: str, clear_report_path: Path,
    exception_reason: str,
) -> EraseResult:
    if not operator.strip() or not exception_reason.strip():
        raise EraseError("operator and failed-Clear exception reason are required")
    disk, failed = failed_clear_report(reports, clear_report_path)
    report = _new_report(disk, EraseLevel.DESTROY, operator)
    report["status"] = "pending_physical_destruction"
    report["media_label"] = failed.get("media_label")
    report["associated_smart_card"] = failed.get("associated_smart_card")
    report["clear_before_destroy"] = {
        "status": "failed_clear", "attempt_id": failed["attempt_id"],
        "report_path": str(clear_report_path.resolve()),
        "original_status": failed["status"], "reason": exception_reason.strip(),
    }
    report["detail"] = "Failed Clear linked as an exception; physical destruction is not yet evidenced."
    path = reports.save(disk, report)
    return EraseResult(EraseLevel.DESTROY, report["status"], 0, 0, path)


def attest_destroy(
    disk: DiskIdentity | None,
    reports: EraseReportStore,
    report_path: Path,
    *,
    operator: str,
    evidence: str,
    method: str,
    performed_by: str,
    location: str,
    performed_at: str,
    media_identity: str,
    procedure_text: str,
    procedure_source: str = "",
    associated_smart_card_status: str = "Unknown",
    associated_smart_card_identity: str = "",
    associated_smart_card_evidence: str = "",
) -> EraseResult:
    if not all(value.strip() for value in (
        operator, evidence, method, performed_by, location, performed_at,
        media_identity, procedure_text,
    )):
        raise EraseError("operator, physical media identity, procedure, method, performer, time, location, and evidence are required")
    try:
        when = datetime.fromisoformat(performed_at.strip())
        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError("timezone required")
        if when > datetime.now(UTC) + timedelta(minutes=5):
            raise ValueError("future time")
    except ValueError as exc:
        raise EraseError("destruction time must be ISO 8601 with a timezone") from exc
    if associated_smart_card_status not in (
        "Destroyed", "Not destroyed", "Unknown", "Not applicable",
    ):
        raise EraseError("associated smart card status is invalid")
    if associated_smart_card_status == "Destroyed" and not associated_smart_card_evidence.strip():
        raise EraseError("smart card destruction needs its own evidence reference")
    try:
        report = reports.load(report_path)
    except EraseReportError as exc:
        raise EraseError(f"cannot read pending destruction record: {exc}") from exc
    target = report.get("target", {})
    if (not isinstance(target, dict)
            or report.get("level") != EraseLevel.DESTROY.value
            or report.get("status") != "pending_physical_destruction"):
        raise EraseError("pending destruction record does not match this target")
    linked_smart_card = report.get("associated_smart_card")
    linked_smart_card_id = (
        linked_smart_card.get("identity") if isinstance(linked_smart_card, dict) else None
    )
    entered_smart_card_id = associated_smart_card_identity.strip()
    if linked_smart_card_id and entered_smart_card_id and entered_smart_card_id != linked_smart_card_id:
        raise EraseError("smart card identity differs from the linked Clear record")
    smart_card_id = linked_smart_card_id or entered_smart_card_id or None
    if associated_smart_card_status == "Not applicable" and smart_card_id:
        raise EraseError("a linked smart card cannot be marked not applicable")
    if associated_smart_card_status == "Destroyed" and not smart_card_id:
        raise EraseError("smart card identity must be recorded before attesting its destruction")
    if disk is None:
        clear = report.get("clear_before_destroy", {})
        if (target.get("kind") != "unattached_media" or not target.get("identifier")
                or not isinstance(clear, dict) or clear.get("status") != "not_performed"
                or not clear.get("reason")):
            raise EraseError("pending destruction record is not unattached media")
    else:
        if (target.get("stable_key") != disk.stable_key
                or target.get("descriptor_key") != disk.descriptor_key
                or target.get("disk_number") != disk.disk_number):
            raise EraseError("pending destruction record does not match this target")
        clear = report.get("clear_before_destroy", {})
        if not isinstance(clear, dict):
            raise EraseError("connected-media destruction record has no Clear outcome")
        if clear.get("status") == "completed_clear":
            if (not clear.get("no_reuse_since_clear_attested_by")
                    or not clear.get("continuity_attested_utc")):
                raise EraseError("connected-media destruction record has no Clear continuity")
            media_data = target.get("media_identity")
            try:
                expected_media = EraseMediaIdentity(**media_data) if media_data else None
            except TypeError as exc:
                raise EraseError("destruction record has invalid CFast media identity") from exc
            verified = verified_clear_report(
                disk, reports, Path(clear.get("report_path", "")), expected_media,
            )
            latest_card = verified["associated_smart_card"]
            latest_card_id = latest_card.get("identity") if isinstance(latest_card, dict) else None
            if (verified["attempt_id"] != clear.get("attempt_id")
                    or verified["media_label"] != report.get("media_label")
                    or latest_card_id != linked_smart_card_id):
                raise EraseError("linked Clear report changed")
            if (isinstance(latest_card, dict)
                    and latest_card.get("destruction_status") == "Destroyed"
                    and associated_smart_card_status != "Destroyed"):
                raise EraseError("linked Clear already records smart card destruction")
        elif clear.get("status") == "failed_clear":
            failed_disk, failed = failed_clear_report(reports, Path(clear.get("report_path", "")))
            failed_card = failed.get("associated_smart_card")
            failed_card_id = failed_card.get("identity") if isinstance(failed_card, dict) else None
            if (not clear.get("reason") or failed_disk.stable_key != disk.stable_key
                    or failed_disk.descriptor_key != disk.descriptor_key
                    or failed.get("target", {}).get("media_identity") != target.get("media_identity")
                    or failed.get("media_label") != report.get("media_label")
                    or failed_card_id != linked_smart_card_id
                    or failed["attempt_id"] != clear.get("attempt_id")):
                raise EraseError("linked failed-Clear exception is invalid")
            if (isinstance(failed_card, dict)
                    and failed_card.get("destruction_status") == "Destroyed"
                    and associated_smart_card_status != "Destroyed"):
                raise EraseError("linked failed Clear already records smart card destruction")
        else:
            raise EraseError("connected-media destruction record has no Clear outcome")
    report["status"] = "operator_attested_destroyed"
    report["associated_smart_card"] = {
        "identity": smart_card_id,
        "destruction_status": associated_smart_card_status,
        "destruction_evidence_reference": associated_smart_card_evidence.strip() or None,
    }
    report["method"] = method.strip()
    report["completed_utc"] = _utc_now()
    report["attested_by"] = operator.strip()
    report["evidence_reference"] = evidence.strip()
    report["destruction"] = {
        "method": method.strip(), "performed_by": performed_by.strip(),
        "location": location.strip(), "performed_at": when.isoformat(),
        "attested_utc": report["completed_utc"],
        "physical_media_identity": media_identity.strip(),
        "procedure_text": procedure_text.strip(),
        "procedure_source": procedure_source.strip() or None,
        "procedure_status": "operator_entered_unverified" if not procedure_source.strip()
        else "operator_entered_with_reference",
        "associated_smart_card": {
            "identity": smart_card_id,
            "status": associated_smart_card_status,
            "evidence_reference": associated_smart_card_evidence.strip() or None,
        },
    }
    report["detail"] = "Physical destruction was attested by the operator; the app did not perform it."
    path = reports.save(disk, report) if disk is not None else reports.save_unattached(report)
    return EraseResult(EraseLevel.DESTROY, report["status"], 0, 0, path)


class EraseWorker:
    def __init__(self, root, disk, store, reports, level, operator, confirmed_disk_number,
                 on_progress, on_done, clear_report_path=None, media_identity=None,
                 media_label="", label_evidence_reference="", associated_smart_card_identity=""):
        self.root = root
        self.disk = disk
        self.store = store
        self.reports = reports
        self.level = level
        self.operator = operator
        self.confirmed_disk_number = confirmed_disk_number
        self.clear_report_path = clear_report_path
        self.media_identity = media_identity
        self.media_label = media_label
        self.label_evidence_reference = label_evidence_reference
        self.associated_smart_card_identity = associated_smart_card_identity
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
                    media_label=self.media_label,
                    label_evidence_reference=self.label_evidence_reference,
                    associated_smart_card_identity=self.associated_smart_card_identity,
                    expected_media_identity=self.media_identity,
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
                    clear_report_path=self.clear_report_path,
                    continuity_confirmed=True,
                    expected_media_identity=self.media_identity,
                )
            else:
                raise EraseError(
                    "Purge is unavailable until a device-specific sanitize backend "
                    "and completion check are validated"
                )
        except Exception as exc:
            self.error = exc
        self.root.after(0, self.on_done, self.result, self.error)
