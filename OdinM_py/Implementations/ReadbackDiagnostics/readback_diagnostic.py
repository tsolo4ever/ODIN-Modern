"""Read-only raw-image comparison; never flash, dismount, flush or change signatures.

Run with the project's Python 3.12 interpreter as administrator. The target is
checked against its current storage identity before and after the read. Reports
contain local device/image metadata and must be kept private with the capture.
"""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import BinaryIO

COMPONENT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(COMPONENT))

CHUNK_BYTES = 8 << 20


def compare_readers(source: BinaryIO, target: BinaryIO, size: int, on_progress=None) -> dict:
    """Compare exactly the image byte range, retaining both complete hashes."""
    if size <= 0:
        raise ValueError("The comparison range must be nonempty")
    expected = hashlib.sha256()
    actual = hashlib.sha256()
    done = 0
    first_difference = None
    differing_chunks = 0
    differing_bytes = 0
    difference_samples = []
    source_head = b""
    target_head = b""
    while done < size:
        wanted = min(CHUNK_BYTES, size - done)
        left = source.read(wanted)
        right = target.read(wanted)
        if len(left) != wanted or len(right) != wanted:
            raise OSError(
                f"Short read at offset {done}: image returned {len(left)}, "
                f"disk returned {len(right)}, expected {wanted}"
            )
        if done == 0:
            source_head = left[:512]
            target_head = right[:512]
        expected.update(left)
        actual.update(right)
        if left != right:
            differing_chunks += 1
            for relative, (a, b) in enumerate(zip(left, right, strict=True)):
                if a != b:
                    differing_bytes += 1
                    if first_difference is None:
                        first_difference = done + relative
                    if len(difference_samples) < 16:
                        difference_samples.append(
                            {"offset": done + relative, "image_byte": a, "target_byte": b}
                        )
        done += wanted
        if on_progress is not None:
            on_progress(done, size)
    digest = expected.hexdigest()
    target_digest = actual.hexdigest()
    return {
        "bytes_compared": done,
        "image_sha256": digest,
        "target_sha256": target_digest,
        "match": digest == target_digest,
        "first_difference_offset": first_difference,
        "first_difference_hex": None if first_difference is None else hex(first_difference),
        "differing_chunks": differing_chunks,
        "differing_byte_count": differing_bytes,
        "difference_samples": difference_samples,
        "chunk_bytes": CHUNK_BYTES,
        "mbr_signature_equal": source_head[440:444] == target_head[440:444],
        "first_sector_equal": source_head == target_head,
    }


def query_identity(number: int) -> dict:
    command = (
        "$ErrorActionPreference='Stop'; "
        "Get-CimInstance -Namespace root/Microsoft/Windows/Storage "
        f"-ClassName MSFT_Disk -Filter 'Number = {number}' | "
        "Select-Object Number,FriendlyName,SerialNumber,UniqueId,Size,"
        "LogicalSectorSize,PhysicalSectorSize,IsBoot,IsSystem,BusType | ConvertTo-Json -Compress"
    )
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    completed = subprocess.run(
        [str(executable), "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=30,
    )
    disk = json.loads(completed.stdout)
    if not isinstance(disk, dict) or int(disk["Number"]) != number:
        raise RuntimeError("Target disk identity was not returned uniquely")
    return disk


def validate_identity(disk: dict, number: int, serial: str, size: int) -> None:
    if int(disk["Number"]) != number:
        raise RuntimeError("Disk number changed")
    if str(disk["SerialNumber"]).strip().casefold() != serial.strip().casefold():
        raise RuntimeError("Disk serial does not match the selected card/reader")
    if disk["IsBoot"] or disk["IsSystem"]:
        raise RuntimeError("Selected disk is a boot/system disk")
    if int(disk["BusType"]) not in (7, 12, 13):
        raise RuntimeError("Selected disk is no longer on USB/SD/MMC")
    if int(disk["Size"]) < size:
        raise RuntimeError(f"Image is {size} bytes, larger than target capacity {disk['Size']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disk", type=int, required=True)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--image", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--length", type=int)
    args = parser.parse_args()
    if args.report.suffix.lower() != ".json" or args.report.exists():
        parser.error("Report must be a new .json file; existing files are never overwritten")
    if str(args.report).startswith("\\\\.\\"):
        parser.error("Report must be an ordinary file, not a device path")
    result = {"read_only": True, "disk_number": args.disk, "image": str(args.image)}
    result["started_at"] = datetime.now().astimezone().isoformat()
    code = 2
    try:
        if args.disk < 0 or not args.serial.strip():
            raise ValueError("An explicit disk number and nonblank serial are required")
        if os.name != "nt" or not ctypes.windll.shell32.IsUserAnAdmin():
            raise PermissionError(
                "Administrator access is required for a read-only physical-disk handle"
            )
        image = args.image.resolve(strict=True)
        if not image.is_file() or image.suffix.lower() != ".img":
            raise ValueError("This diagnostic accepts a plain raw .img file only")
        stat = image.stat()
        length = args.length if args.length is not None else stat.st_size - args.offset
        if args.offset < 0 or length <= 0 or args.offset + length > stat.st_size:
            raise ValueError("Requested comparison range is outside the source image")
        result["comparison_offset"] = args.offset
        result["comparison_length"] = length
        disk = query_identity(args.disk)
        validate_identity(disk, args.disk, args.serial, stat.st_size)
        result["disk_identity"] = disk
        progress_path = args.report.with_suffix(".progress.json")
        last_percent = -1

        def progress(done: int, total: int) -> None:
            nonlocal last_percent
            percent = done * 100 // total
            if percent != last_percent:
                last_percent = percent
                progress_path.write_text(
                    json.dumps({"percent": percent, "bytes_read": done, "total": total}),
                    encoding="utf-8",
                )

        # This module exposes only GENERIC_READ opens and ReadFile; it has no
        # write, lock/dismount, signature or property-refresh operation.
        from raw_disk import Win32RawDiskReader

        args.report.parent.mkdir(parents=True, exist_ok=True)
        with Win32RawDiskReader(rf"\\.\PhysicalDrive{args.disk}") as reader:
            with image.open("rb") as source:
                source.seek(args.offset)
                reader.seek(args.offset)
                result.update(compare_readers(source, reader, length, progress))
        if args.offset:
            if result["first_difference_offset"] is not None:
                result["first_difference_offset"] += args.offset
                result["first_difference_hex"] = hex(result["first_difference_offset"])
            for sample in result["difference_samples"]:
                sample["offset"] += args.offset
            result["mbr_signature_equal"] = None
            result["first_sector_equal"] = None
        current = query_identity(args.disk)
        validate_identity(current, args.disk, args.serial, stat.st_size)
        for key in ("UniqueId", "Size", "LogicalSectorSize", "PhysicalSectorSize"):
            if current[key] != disk[key]:
                raise RuntimeError(f"Target identity changed while reading: {key}")
        after = image.stat()
        if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
            raise RuntimeError("Source image changed during comparison")
        result["identity_stable"] = True
        result["source_metadata_stable"] = True
        code = 0 if result["match"] else 1
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["match"] = False
    result["finished_at"] = datetime.now().astimezone().isoformat()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
