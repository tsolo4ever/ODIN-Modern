"""Durable per-target records for guarded erase attempts."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
import ctypes
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from drive_manager import get_path_disk_number, get_system_disk_number
from guarded_flash_safety import DiskIdentity


class EraseReportError(RuntimeError):
    pass


def default_report_root() -> Path:
    program_data = os.environ.get("ProgramData", "")
    if not program_data:
        raise EraseReportError("Windows ProgramData location is unavailable")
    return Path(program_data) / "OdinM_py" / "erase_reports"


@dataclass
class EraseReportStore:
    root: Path = field(default_factory=default_report_root)
    disk_number_provider: Callable[[str], int] = get_path_disk_number
    system_disk_provider: Callable[[], int] = get_system_disk_number

    def ensure_safe(self, disk: DiskIdentity) -> None:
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
        if report_disk < 0 or system_disk < 0 or report_disk != system_disk:
            raise EraseReportError("report directory must be on the verified Windows system disk")
        if report_disk == disk.disk_number:
            raise EraseReportError("report directory is on the selected target")
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise EraseReportError(f"cannot create report directory: {exc}") from exc

    def save(self, disk: DiskIdentity, report: dict[str, Any]) -> Path:
        self.ensure_safe(disk)
        try:
            attempt_id = str(uuid.UUID(str(report["attempt_id"])))
        except (KeyError, TypeError, ValueError) as exc:
            raise EraseReportError("invalid erase attempt ID") from exc
        target = self.root.resolve() / f"{attempt_id}.json"
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", newline="\n", dir=target.parent,
                prefix=target.name + ".", suffix=".tmp", delete=False,
            ) as stream:
                json.dump(report, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
                temporary = Path(stream.name)
            os.replace(temporary, target)
            return target
        except OSError as exc:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise EraseReportError(f"cannot save erase report: {exc}") from exc
