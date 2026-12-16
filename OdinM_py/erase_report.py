"""Durable per-target records for guarded erase attempts."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
import ctypes
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from drive_manager import get_path_disk_number, get_system_disk_number
from guarded_flash_safety import (
    DiskIdentity, ProtectedHardwareStore, query_windows_storage_inventory,
)

REPORT_LIMIT_BYTES = 1_000_000
ACTIVE_HEADROOM_BYTES = 16_384
ODIN_REPORT_ROOT = Path(r"D:\Utilities\Odin_py")
_REPORT_NAME = re.compile(r"(?:Clear_[A-Za-z0-9_-]+_[A-Za-z0-9_-]+_)?([0-9a-f-]{36})\.json\Z")


class EraseReportError(RuntimeError):
    pass


def default_report_root() -> Path:
    return ODIN_REPORT_ROOT


def _safe_name(value: Any) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip()).strip("_")
    return cleaned[:48] or "unknown"


@dataclass
class EraseReportStore:
    root: Path = field(default_factory=default_report_root)
    disk_number_provider: Callable[[str], int] = get_path_disk_number
    system_disk_provider: Callable[[], int] = get_system_disk_number
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory

    def _uses_protected_report_root(self) -> bool:
        return os.path.normcase(os.path.abspath(self.root)) == os.path.normcase(
            os.path.abspath(ODIN_REPORT_ROOT)
        )

    def ensure_root_safe(self) -> int:
        root = self.root.resolve()
        if os.name == "nt":
            existing = root
            while not existing.exists() and existing != existing.parent:
                existing = existing.parent
            volume_path = ctypes.create_unicode_buffer(1024)
            if not ctypes.windll.kernel32.GetVolumePathNameW(
                str(existing), volume_path, len(volume_path)
            ):
                raise EraseReportError("cannot establish report volume ownership")
            if os.path.normcase(os.path.normpath(volume_path.value)) != os.path.normcase(
                os.path.normpath(root.anchor)
            ):
                raise EraseReportError("report directory is on a mounted volume")
        report_disk = self.disk_number_provider(str(root))
        system_disk = self.system_disk_provider()
        if report_disk < 0 or system_disk < 0:
            raise EraseReportError("report disk or Windows system disk cannot be identified")
        if self._uses_protected_report_root():
            if root != self.root.absolute():
                raise EraseReportError("report root resolves to a different path")
            try:
                records = ProtectedHardwareStore(root / "guarded_protected_hardware.json").load()
                disks = self.inventory_provider()
            except Exception as exc:
                raise EraseReportError(f"cannot validate protected report disk: {exc}") from exc
            matches = [disk for disk in disks if disk.disk_number == report_disk]
            if len(matches) != 1 or not records:
                raise EraseReportError("protected report disk identity is absent or ambiguous")
            disk = matches[0]
            if (not disk.classification_complete or not disk.stable_key
                    or sum(item.stable_key == disk.stable_key for item in disks) != 1
                    or not any(record.stable_key == disk.stable_key
                               and record.descriptor_key == disk.descriptor_key
                               for record in records)):
                raise EraseReportError("report disk does not match the protected hardware baseline")
        elif report_disk != system_disk:
            raise EraseReportError("report directory must be on the verified Windows system disk")
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise EraseReportError(f"cannot create report directory: {exc}") from exc
        return report_disk

    def ensure_safe(self, disk: DiskIdentity) -> None:
        report_disk = self.ensure_root_safe()
        if report_disk == disk.disk_number:
            raise EraseReportError("report directory is on the selected target")

    def save(self, disk: DiskIdentity, report: dict[str, Any]) -> Path:
        self.ensure_safe(disk)
        return self._save(report)

    def save_unattached(self, report: dict[str, Any]) -> Path:
        self.ensure_root_safe()
        return self._save(report)

    def _save(self, report: dict[str, Any]) -> Path:
        try:
            attempt_id = str(uuid.UUID(str(report["attempt_id"])))
        except (KeyError, TypeError, ValueError) as exc:
            raise EraseReportError("invalid erase attempt ID") from exc
        level = report.get("level")
        if level not in {"Clear", "Destroy"}:
            raise EraseReportError("invalid erase report level")
        folder = self.root.resolve() / ("Clear" if level == "Clear" else "Destroyed")
        if folder.exists() and folder.resolve() != folder.absolute():
            raise EraseReportError("report directory resolves to a different path")
        target_data = report.get("target")
        if not isinstance(target_data, dict):
            raise EraseReportError("erase report target is invalid")
        media = target_data.get("media_identity")
        identity = media if isinstance(media, dict) else target_data
        completed = (level == "Clear" and report.get("status") == "completed_clear"
                     and report.get("completed_utc")
                     and isinstance(target_data.get("size_bytes"), int)
                     and report.get("bytes_written") == target_data["size_bytes"]
                     and report.get("bytes_verified") == target_data["size_bytes"])
        prefix = (f"Clear_{_safe_name(identity.get('model'))}_{_safe_name(identity.get('serial'))}_"
                  if completed else "")
        target = folder / f"{prefix}{attempt_id}.json"
        legacy = folder / f"{attempt_id}.json"
        encoded = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
        limit = REPORT_LIMIT_BYTES - (ACTIVE_HEADROOM_BYTES if report.get("status") in {
            "authorized", "in_progress_or_interrupted",
        } else 0)
        if len(encoded) > limit:
            raise EraseReportError(f"erase report exceeds {REPORT_LIMIT_BYTES} byte limit")
        temporary: Path | None = None
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if folder.resolve() != folder.absolute():
                raise EraseReportError("report directory resolves to a different path")
            with tempfile.NamedTemporaryFile(
                "wb", dir=target.parent,
                prefix=target.name + ".", suffix=".tmp", delete=False,
            ) as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
                temporary = Path(stream.name)
            os.replace(temporary, target)
            if completed and legacy != target:
                try:
                    legacy.unlink(missing_ok=True)
                except OSError:
                    pass  # The verified report is durable; a stale preflight copy can be cleaned later.
            return target
        except OSError as exc:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise EraseReportError(f"cannot save erase report: {exc}") from exc

    def load(self, path: Path) -> dict[str, Any]:
        self.ensure_root_safe()
        return self._load_validated(path)

    def _load_validated(self, path: Path) -> dict[str, Any]:
        resolved = path.resolve()
        if resolved.parent not in {self.root.resolve() / "Clear", self.root.resolve() / "Destroyed"}:
            raise EraseReportError("report is outside the report directory")
        match = _REPORT_NAME.fullmatch(resolved.name)
        if match is None:
            raise EraseReportError("invalid erase report filename")
        try:
            attempt_id = str(uuid.UUID(match.group(1)))
            if resolved.stat().st_size > REPORT_LIMIT_BYTES:
                raise EraseReportError("erase report exceeds size limit")
            report = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise EraseReportError(f"cannot read erase report: {exc}") from exc
        if not isinstance(report, dict) or report.get("attempt_id") != attempt_id:
            raise EraseReportError("erase report ID does not match its filename")
        if report.get("level") not in {"Clear", "Destroy"}:
            raise EraseReportError("erase report level is invalid")
        expected_folder = "Clear" if report["level"] == "Clear" else "Destroyed"
        if resolved.parent.name != expected_folder:
            raise EraseReportError("erase report level does not match its directory")
        return report

    def list_reports(self, *, level: str | None = None) -> list[tuple[Path, dict[str, Any]]]:
        self.ensure_root_safe()
        found = []
        folders = ("Clear", "Destroy") if level is None else (
            (level,) if level in {"Clear", "Destroy"} else ()
        )
        for name in folders:
            folder = self.root.resolve() / ("Destroyed" if name == "Destroy" else name)
            for path in folder.glob("*.json"):
                try:
                    report = self._load_validated(path)
                except EraseReportError:
                    continue
                if level is None or report.get("level") == level:
                    found.append((path, report))
        return sorted(found, key=lambda item: str(item[1].get("started_utc", "")), reverse=True)
