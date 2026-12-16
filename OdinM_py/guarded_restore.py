"""Strict image preflight and mandatory-verify restore for guarded fixed disks."""

from __future__ import annotations

import ctypes
import gzip
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from compact_image import (
    EXT4_MANIFEST_FORMAT,
    EXT4_MANIFEST_SCHEMA,
    MANIFEST_FORMAT,
    MANIFEST_SCHEMA,
    compact_manifest_path,
    minimum_target_bytes,
    parse_mbr_layout,
)
from clone_worker import CloneStatus
from guarded_flash_safety import (
    DiskIdentity,
    EligibilityDecision,
    ProtectedHardwareStore,
    list_guarded_candidates,
    query_windows_storage_inventory,
    revalidate_target,
)
from partition_reader import PartitionReadError, read_mbr_partitions_strict
from hash_config import HashConfig
from iso_image import is_prepared_iso_image
from odin_container import has_odin_magic
from odin_worker import (
    OdinRestoreOperationError,
    OdinRestoreSource,
    OdinRestoreSourceError,
    preflight_odin_source,
    validate_odin_source_unchanged,
    verify_payload_ranges,
    write_payload_ranges,
)
from scripts import pyimager
from used_block_archive import (
    ARCHIVE_SUFFIX,
    UsedBlockArchiveCancelled,
    UsedBlockArchiveError,
    extract_archive,
    load_archive,
    restore_partition_payloads,
    verify_target_ranges,
)


CHUNK_BYTES = 8 << 20
MIN_SECTOR_BYTES = 512
_MBR_SIGNATURE_START = 0x1B8
_MBR_SIGNATURE_END = 0x1BC
_signature_lock = threading.Lock()
_issued_signatures: set[int] = set()
HEX_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
UUID_TEXT = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
CLEANUP_ID_TEXT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
CLEANUP_FILENAME_TEXT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,127}$")
LINUX_ID_TEXT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
LINUX_VERSION_TEXT = re.compile(r"^[0-9]+(?:\.[0-9]+)*$")


class GuardedImageError(ValueError):
    pass


class GuardedRestoreError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        target_not_trusted: bool = False,
        retained_volume_locks: tuple[Any, ...] = (),
    ):
        super().__init__(message)
        self.target_not_trusted = target_not_trusted
        self.retained_volume_locks = retained_volume_locks


@dataclass(frozen=True)
class GuardedImagePlan:
    original_path: Path
    source_path: Path
    image_format: str
    write_bytes: int
    required_capacity: int
    sha256: str
    temporary_source: bool = False
    manifest_path: Path | None = None
    source_file_bytes: int = 0
    archive_manifest: dict[str, Any] | None = None
    odin_source: OdinRestoreSource | None = None

    def cleanup(self) -> None:
        if self.odin_source is not None:
            self.odin_source.cleanup()
        elif self.temporary_source and self.source_path.is_file():
            self.source_path.unlink(missing_ok=True)

    @property
    def summary(self) -> str:
        summary = (
            f"{self.original_path.name} [{self.image_format}], {self.write_bytes} bytes, "
            f"SHA-256 {self.sha256}"
        )
        if self.odin_source is not None:
            summary += f", verify {self.odin_source.verification_strategy}"
        return summary


@dataclass(frozen=True)
class GuardedRestoreResult:
    bytes_written: int
    source_sha256: str
    target_sha256: str
    verified: bool
    cancelled: bool
    target_not_trusted: bool
    elapsed_seconds: float
    signature_randomized: bool = False
    retained_volume_locks: tuple[Any, ...] = ()


def release_volume_locks(volumes: tuple[Any, ...] | list[Any]) -> None:
    for volume in volumes:
        try:
            volume.unlock()
        except OSError:
            pass
        try:
            volume.close()
        except OSError:
            pass


def _randomize_locked_disk_signature(
    raw_path: str,
    *,
    verified_sector: bytes,
    attached_signatures: set[int],
    disk_factory: Callable[..., Any],
    flush_disk: Callable[[Any], None],
    log: Callable[[str], None],
) -> bytes:
    with disk_factory(raw_path, write=True) as target:
        sector_size = target.sector_size
        target.seek(0)
        sector = target.read(sector_size)
        if len(sector) != sector_size or sector != verified_sector:
            raise GuardedRestoreError(
                "target MBR sector changed after verification",
                target_not_trusted=True,
            )
        source_signature = int.from_bytes(
            sector[_MBR_SIGNATURE_START:_MBR_SIGNATURE_END], "little"
        )
        with _signature_lock:
            unavailable = attached_signatures | _issued_signatures | {0, source_signature}
            while (new_signature := int.from_bytes(os.urandom(4), "little")) in unavailable:
                pass
            _issued_signatures.add(new_signature)
        signature = new_signature.to_bytes(4, "little")
        patched = sector[:_MBR_SIGNATURE_START] + signature + sector[_MBR_SIGNATURE_END:]
        target.seek(0)
        if target.write(patched) != len(patched):
            raise GuardedRestoreError("short MBR signature write", target_not_trusted=True)
        flush_disk(target)
        target.seek(0)
        if target.read(sector_size) != patched:
            raise GuardedRestoreError("MBR signature read-back mismatch", target_not_trusted=True)
        log(f"Unique MBR signature {new_signature:08X} written and read back before Windows refresh.")
        if not target.update_properties():
            raise GuardedRestoreError(
                "Windows disk-property refresh failed after signature change",
                target_not_trusted=True,
            )
    return signature


def requires_native_restore(image_path: str | os.PathLike[str]) -> bool:
    """Return whether Multi Flash must use the native guarded image reader."""

    path = Path(image_path)
    name = path.name.casefold()
    return (
        is_prepared_iso_image(path)
        or has_odin_magic(path)
        or name.endswith(ARCHIVE_SUFFIX)
        or name.endswith(".compact.img")
    )


def resolve_multi_flash_target(
    disk_number: int,
    image_path: str,
    store: ProtectedHardwareStore,
    *,
    expected_size: int = 0,
    expected_serial: str = "",
    expected_model: str = "",
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory,
) -> DiskIdentity:
    """Resolve one confirmed removable slot into a guarded disk snapshot."""

    decisions = list_guarded_candidates(
        store,
        image_path=image_path,
        inventory_provider=inventory_provider,
    )
    matches = [decision for decision in decisions if decision.disk.disk_number == disk_number]
    if len(matches) != 1:
        raise GuardedRestoreError("confirmed Multi Flash disk is missing or duplicated")
    decision = matches[0]
    if not decision.eligible:
        raise GuardedRestoreError(
            "confirmed Multi Flash disk is no longer eligible: " + "; ".join(decision.reasons)
        )
    disk = decision.disk
    if disk.bus_type not in {7, 12, 13}:
        raise GuardedRestoreError("Multi Flash target is no longer on a USB, SD, or MMC bus")
    if expected_size > 0 and disk.size_bytes != expected_size:
        raise GuardedRestoreError("Multi Flash target capacity changed before preflight")
    if expected_serial and disk.serial.strip().casefold() != expected_serial.strip().casefold():
        raise GuardedRestoreError("Multi Flash target serial changed before preflight")
    if expected_model:
        expected_name = " ".join(expected_model.strip().casefold().split())
        model_names = {
            " ".join(disk.model.strip().casefold().split()),
            " ".join(f"{disk.manufacturer} {disk.model}".strip().casefold().split()),
        }
        if expected_name not in model_names:
            raise GuardedRestoreError("Multi Flash target model changed before preflight")
    return disk


def require_partition_hash_policy(
    image_path: str,
    *,
    hash_config_provider: Callable[[], Any] = HashConfig,
) -> tuple[int, ...]:
    """Require reusable partition hashes before Multi Flash changes sector 0."""

    enabled = hash_config_provider().get_enabled_partitions(image_path)
    if 0 in enabled:
        raise GuardedRestoreError(
            "native Multi Flash requires partition hashes; whole-disk hashes become "
            "invalid after the MBR disk signature is randomized"
        )
    partitions = []
    for number, config in sorted(enabled.items()):
        if number <= 0:
            continue
        has_value = bool(
            (config.get("sha1_enabled") and config.get("sha1_value"))
            or (config.get("sha256_enabled") and config.get("sha256_value"))
        )
        if not has_value:
            raise GuardedRestoreError(
                f"no enabled hash value exists for configured partition {number}"
            )
        partitions.append(number)
    if not partitions:
        raise GuardedRestoreError(
            "native Multi Flash requires at least one configured partition hash "
            "before it can randomize the MBR disk signature"
        )
    return tuple(partitions)


def _configured_policy_checks(
    plan: GuardedImagePlan,
    raw_path: str,
    *,
    disk_factory: Callable[..., Any],
    hash_config_provider: Callable[[], Any],
    should_cancel: Callable[[], bool] | None,
    on_progress: Callable[[str, int, int], None],
    on_log: Callable[[str], None],
) -> bool:
    enabled = hash_config_provider().get_enabled_partitions(str(plan.original_path))
    if not enabled:
        on_log("No additional configured partition hashes apply to this image.")
        return True
    partition_configs = [(number, cfg) for number, cfg in sorted(enabled.items()) if number > 0]
    if enabled.get(0) is not None and partition_configs:
        raise GuardedRestoreError(
            "whole-disk and partition-specific hashes are both enabled",
            target_not_trusted=True,
        )
    if partition_configs:
        partitions = {item.number: item for item in read_mbr_partitions_strict(raw_path)}
        regions = []
        for number, config in partition_configs:
            partition = partitions.get(number)
            if partition is None:
                raise GuardedRestoreError(
                    f"configured target partition {number} was not found",
                    target_not_trusted=True,
                )
            regions.append((f"partition {number}", config, partition.offset, partition.size))
    else:
        regions = [("whole written image", enabled[0], 0, plan.write_bytes)]

    with disk_factory(raw_path) as target:
        for label, config, offset, length in regions:
            checks = {
                "SHA-1": (
                    bool(config.get("sha1_enabled")),
                    str(config.get("sha1_value") or "").lower(),
                ),
                "SHA-256": (
                    bool(config.get("sha256_enabled")),
                    str(config.get("sha256_value") or "").lower(),
                ),
            }
            if not any(active and expected for active, expected in checks.values()):
                raise GuardedRestoreError(
                    f"no enabled hash value exists for {label}", target_not_trusted=True
                )
            sha1 = hashlib.sha1()
            sha256 = hashlib.sha256()
            done = 0
            target.seek(offset)
            while done < length:
                if should_cancel is not None and should_cancel():
                    return False
                block = target.read(min(CHUNK_BYTES, length - done))
                if not block:
                    raise GuardedRestoreError(
                        f"short read while checking {label}", target_not_trusted=True
                    )
                sha1.update(block)
                sha256.update(block)
                done += len(block)
                on_progress("policy", done, length)
            actual = {"SHA-1": sha1.hexdigest(), "SHA-256": sha256.hexdigest()}
            for algorithm, (active, expected) in checks.items():
                if active:
                    if not expected or actual[algorithm] != expected:
                        raise GuardedRestoreError(
                            f"configured {label} {algorithm} mismatch",
                            target_not_trusted=True,
                        )
                    on_log(f"Configured {label} {algorithm} passed.")
    return True


def _hash_stream(
    stream,
    *,
    limit: int | None = None,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    phase: str = "preflight",
) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    while limit is None or total < limit:
        if should_cancel is not None and should_cancel():
            raise GuardedImageError("image preflight was cancelled")
        wanted = CHUNK_BYTES if limit is None else min(CHUNK_BYTES, limit - total)
        block = stream.read(wanted)
        if not block:
            break
        digest.update(block)
        total += len(block)
        if on_progress:
            on_progress(phase, total, limit or 0)
    if limit is not None and total != limit:
        raise GuardedImageError(f"short image read: expected {limit} bytes, read {total}")
    return digest.hexdigest(), total


def _require_object(value: Any, label: str, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise GuardedImageError(f"compact manifest {label} schema is invalid")
    return value


def _positive_int(value: Any, label: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise GuardedImageError(f"compact manifest {label} must be an integer")
    if value < 0 or (value == 0 and not allow_zero):
        raise GuardedImageError(f"compact manifest {label} is out of range")
    return value


def _validate_partition_record(value: Any, label: str) -> dict[str, Any]:
    record = _require_object(
        value,
        label,
        {
            "number",
            "kind",
            "type_code",
            "start_lba",
            "sector_count",
            "table_lba",
            "bootable",
            "type",
        },
    )
    _positive_int(record["number"], f"{label}.number")
    _positive_int(record["start_lba"], f"{label}.start_lba")
    _positive_int(record["sector_count"], f"{label}.sector_count")
    _positive_int(record["table_lba"], f"{label}.table_lba", allow_zero=True)
    _positive_int(record["type_code"], f"{label}.type_code")
    if record["kind"] not in ("primary", "logical") or not isinstance(record["bootable"], bool):
        raise GuardedImageError(f"compact manifest {label} partition schema is invalid")
    if record["type"] != f"0x{record['type_code']:02X}":
        raise GuardedImageError(f"compact manifest {label} partition type is inconsistent")
    return record


def _validate_cleanup_record(value: Any) -> dict[str, Any]:
    record = _require_object(
        value,
        "cleanup",
        {
            "format",
            "installer_id",
            "source_filename",
            "source_sha256",
            "linux_id",
            "linux_versions",
            "install_contract",
            "installed_path",
            "schedule_path",
            "installed",
        },
    )
    versions = record["linux_versions"]
    string_fields = (
        "format",
        "installer_id",
        "source_filename",
        "source_sha256",
        "linux_id",
        "install_contract",
        "installed_path",
        "schedule_path",
    )
    if (
        any(not isinstance(record[field], str) for field in string_fields)
        or record["format"] != "odinm-cleanup-installer-v1"
        or not CLEANUP_ID_TEXT.fullmatch(record["installer_id"])
        or not CLEANUP_FILENAME_TEXT.fullmatch(record["source_filename"])
        or not HEX_SHA256.fullmatch(record["source_sha256"])
        or not LINUX_ID_TEXT.fullmatch(record["linux_id"])
        or not isinstance(versions, list)
        or not versions
        or any(not isinstance(version, str) for version in versions)
        or len(set(versions)) != len(versions)
        or any(not LINUX_VERSION_TEXT.fullmatch(version) for version in versions)
        or record["install_contract"] != "sh-install-root-v1"
        or record["installed_path"] != "/usr/local/sbin/roulette-profile-cleanup"
        or record["schedule_path"] != "/etc/cron.d/roulette-profile-cleanup"
        or record["installed"] is not True
    ):
        raise GuardedImageError("compact manifest cleanup schema is invalid")
    if record["linux_id"] != "ubuntu" or "12.04" not in versions:
        raise GuardedImageError("compact manifest cleanup Linux version is unsupported")
    return record


def _validate_ext4_records(
    root: dict[str, Any], disk_size: int, sector_size: int, capture_length: int
) -> int:
    if "cleanup" in root:
        _validate_cleanup_record(root["cleanup"])
    source_layout = _require_object(
        root["source_layout"],
        "source_layout",
        {"partition_style", "extended_start_lba", "extended_sector_count", "partitions"},
    )
    filesystem = _require_object(
        root["filesystem"],
        "filesystem",
        {
            "partition_number",
            "uuid",
            "block_size",
            "original_start_lba",
            "original_sector_count",
            "compact_sector_count",
            "minimum_blocks",
            "buffer_bytes",
            "prefix_bytes",
            "type",
        },
    )
    expansion = _require_object(
        root["expansion"],
        "expansion",
        {
            "root_uuid",
            "swap_uuid",
            "swap_sector_count",
            "alignment_sectors",
            "minimum_target_bytes",
            "installed_script_sha256",
            "armed",
        },
    )
    omitted = root["omitted_partitions"]
    if not isinstance(omitted, list) or len(omitted) != 1:
        raise GuardedImageError("compact manifest omitted swap schema is invalid")
    swap = _require_object(
        omitted[0],
        "omitted_partitions[0]",
        {"partition_number", "uuid", "original_start_lba", "sector_count", "type"},
    )
    if source_layout["partition_style"] != "MBR" or not isinstance(
        source_layout["partitions"], list
    ):
        raise GuardedImageError("compact manifest source layout is invalid")
    source_partitions = [
        _validate_partition_record(item, f"source_layout.partitions[{index}]")
        for index, item in enumerate(source_layout["partitions"])
    ]
    if len(source_partitions) != 2 or len({item["number"] for item in source_partitions}) != 2:
        raise GuardedImageError(
            "compact manifest source must contain exactly one root and one swap partition"
        )
    image_partitions = root["layout"]["partitions"]
    if not isinstance(image_partitions, list) or len(image_partitions) != 1:
        raise GuardedImageError("ext4 compact image must contain exactly one partition")
    if (
        root["layout"]["extended_start_lba"] is not None
        or root["layout"]["extended_sector_count"] is not None
    ):
        raise GuardedImageError("ext4 compact image must not contain an extended partition")
    image_root = _validate_partition_record(image_partitions[0], "layout.partitions[0]")
    for key in (
        "partition_number",
        "block_size",
        "original_start_lba",
        "original_sector_count",
        "compact_sector_count",
        "minimum_blocks",
        "buffer_bytes",
        "prefix_bytes",
    ):
        _positive_int(filesystem[key], f"filesystem.{key}")
    for key in ("partition_number", "original_start_lba", "sector_count"):
        _positive_int(swap[key], f"omitted_partitions[0].{key}")
    for key in ("swap_sector_count", "alignment_sectors", "minimum_target_bytes"):
        _positive_int(expansion[key], f"expansion.{key}")
    if filesystem["type"] != "ext4" or swap["type"] != "linux-swap":
        raise GuardedImageError("compact manifest filesystem types are invalid")
    if not UUID_TEXT.fullmatch(str(filesystem["uuid"])) or not UUID_TEXT.fullmatch(
        str(swap["uuid"])
    ):
        raise GuardedImageError("compact manifest filesystem UUID is invalid")
    if expansion["armed"] is not True or not HEX_SHA256.fullmatch(
        str(expansion["installed_script_sha256"])
    ):
        raise GuardedImageError("compact manifest expansion hook is not valid")
    if filesystem["buffer_bytes"] != 64 << 20:
        raise GuardedImageError("compact manifest ext4 buffer is unsupported")
    if filesystem["block_size"] not in (1024, 2048, 4096):
        raise GuardedImageError("compact manifest ext4 block size is unsupported")
    if filesystem["buffer_bytes"] % filesystem["block_size"]:
        raise GuardedImageError("compact manifest ext4 buffer is not block aligned")
    compact_bytes = filesystem["compact_sector_count"] * sector_size
    expected_compact_bytes = (
        filesystem["minimum_blocks"] * filesystem["block_size"] + filesystem["buffer_bytes"]
    )
    if compact_bytes != expected_compact_bytes:
        raise GuardedImageError("compact manifest ext4 minimum and buffer are inconsistent")
    if filesystem["compact_sector_count"] > filesystem["original_sector_count"]:
        raise GuardedImageError("compact manifest ext4 size exceeds the source filesystem")
    if filesystem["prefix_bytes"] != filesystem["original_start_lba"] * sector_size:
        raise GuardedImageError("compact manifest prefix length is inconsistent")
    if filesystem["partition_number"] != 1 or image_root["number"] != 1:
        raise GuardedImageError("compact manifest root must be partition 1")
    if image_root["type_code"] != 0x83 or not image_root["bootable"]:
        raise GuardedImageError("compact manifest root partition is not bootable ext4")
    if (
        image_root["start_lba"] != filesystem["original_start_lba"]
        or image_root["sector_count"] != filesystem["compact_sector_count"]
        or capture_length
        != image_root["start_lba"] * sector_size + image_root["sector_count"] * sector_size
    ):
        raise GuardedImageError("compact manifest ext4 geometry is inconsistent")
    source_root = next(
        (item for item in source_partitions if item["number"] == filesystem["partition_number"]),
        None,
    )
    source_swap = next(
        (item for item in source_partitions if item["number"] == swap["partition_number"]),
        None,
    )
    if source_root is None or source_swap is None:
        raise GuardedImageError("compact manifest source partitions are incomplete")
    if (
        source_root["type_code"] != 0x83
        or source_root["kind"] != "primary"
        or not source_root["bootable"]
        or source_root["start_lba"] != filesystem["original_start_lba"]
        or source_root["sector_count"] != filesystem["original_sector_count"]
        or source_swap["type_code"] != 0x82
        or source_swap["start_lba"] != swap["original_start_lba"]
        or source_swap["sector_count"] != swap["sector_count"]
    ):
        raise GuardedImageError("compact manifest source geometry is inconsistent")
    disk_sectors = disk_size // sector_size
    if any(item["start_lba"] + item["sector_count"] > disk_sectors for item in source_partitions):
        raise GuardedImageError("compact manifest source partition exceeds the source disk")
    if source_swap["kind"] == "logical":
        extended_start = source_layout["extended_start_lba"]
        extended_count = source_layout["extended_sector_count"]
        if (
            not isinstance(extended_start, int)
            or not isinstance(extended_count, int)
            or extended_start <= 0
            or extended_count <= 0
            or source_swap["start_lba"] < extended_start
            or source_swap["start_lba"] + source_swap["sector_count"]
            > extended_start + extended_count
        ):
            raise GuardedImageError("compact manifest source extended geometry is invalid")
    elif (
        source_layout["extended_start_lba"] is not None
        or source_layout["extended_sector_count"] is not None
    ):
        raise GuardedImageError("compact manifest source extended geometry is unexpected")
    if (
        str(expansion["root_uuid"]).casefold() != str(filesystem["uuid"]).casefold()
        or str(expansion["swap_uuid"]).casefold() != str(swap["uuid"]).casefold()
        or expansion["swap_sector_count"] != swap["sector_count"]
    ):
        raise GuardedImageError("compact manifest expansion identity is inconsistent")
    required = minimum_target_bytes(
        image_root["start_lba"],
        image_root["sector_count"],
        swap["sector_count"],
        expansion["alignment_sectors"],
        sector_size,
    )
    if expansion["minimum_target_bytes"] != required or required > disk_size:
        raise GuardedImageError("compact manifest minimum target capacity is inconsistent")
    return required


def _load_compact_manifest(path: Path) -> tuple[dict[str, Any], int, int, str, int]:
    manifest_path = compact_manifest_path(path)
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise GuardedImageError(f"matching compact manifest is missing: {manifest_path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise GuardedImageError(f"compact manifest is unreadable: {exc}") from exc
    if not isinstance(payload, dict):
        raise GuardedImageError("compact manifest root schema is invalid")
    legacy = (
        payload.get("schema_version") == MANIFEST_SCHEMA
        and payload.get("format") == MANIFEST_FORMAT
    )
    ext4_compact = (
        payload.get("schema_version") == EXT4_MANIFEST_SCHEMA
        and payload.get("format") == EXT4_MANIFEST_FORMAT
    )
    if legacy:
        root_keys = {"schema_version", "format", "source", "capture", "layout"}
    elif ext4_compact:
        root_keys = {
            "schema_version",
            "format",
            "source",
            "capture",
            "layout",
            "source_layout",
            "filesystem",
            "omitted_partitions",
            "expansion",
        }
        if "cleanup" in payload:
            root_keys.add("cleanup")
    else:
        raise GuardedImageError("compact manifest version or format is unsupported")
    root = _require_object(payload, "root", root_keys)
    source = _require_object(
        root["source"],
        "source",
        {
            "disk",
            "disk_size",
            "sector_size",
            "disk_signature",
            "vendor",
            "product",
            "serial",
            "removable",
        },
    )
    capture = _require_object(
        root["capture"],
        "capture",
        {
            "offset",
            "length",
            "saved_trailing_bytes",
            "bytes_written",
            "bad_sector_count",
            "digests",
            "started_utc",
            "finished_utc",
        },
    )
    layout = _require_object(
        root["layout"],
        "layout",
        {"partition_style", "extended_start_lba", "extended_sector_count", "partitions"},
    )
    disk_size = _positive_int(source["disk_size"], "source.disk_size")
    sector_size = _positive_int(source["sector_size"], "source.sector_size")
    capture_length = _positive_int(capture["length"], "capture.length")
    bytes_written = _positive_int(capture["bytes_written"], "capture.bytes_written")
    saved = _positive_int(
        capture["saved_trailing_bytes"], "capture.saved_trailing_bytes", allow_zero=True
    )
    bad_sectors = _positive_int(
        capture["bad_sector_count"], "capture.bad_sector_count", allow_zero=True
    )
    if sector_size not in (512, 1024, 2048, 4096):
        raise GuardedImageError("compact manifest sector size is unsupported")
    if capture["offset"] != 0 or capture_length != bytes_written:
        raise GuardedImageError("compact manifest capture length is inconsistent")
    if capture_length + saved != disk_size or capture_length % sector_size:
        raise GuardedImageError("compact manifest capacity accounting is inconsistent")
    if bad_sectors:
        raise GuardedImageError("compact image contains recovered bad-sector substitutions")
    signature = str(source["disk_signature"])
    if not re.fullmatch(r"[0-9a-fA-F]{8}", signature):
        raise GuardedImageError("compact manifest disk signature is invalid")
    digests = capture["digests"]
    if (
        not isinstance(digests, dict)
        or "sha256" not in digests
        or not set(digests).issubset({"sha256", "sha1"})
    ):
        raise GuardedImageError("compact manifest digest schema is invalid")
    sha256 = str(digests.get("sha256") or "")
    if not HEX_SHA256.fullmatch(sha256):
        raise GuardedImageError("compact manifest SHA-256 is missing or invalid")
    if layout["partition_style"] != "MBR" or not isinstance(layout["partitions"], list):
        raise GuardedImageError("compact manifest partition layout is invalid")
    required_capacity = capture_length
    if ext4_compact:
        required_capacity = _validate_ext4_records(root, disk_size, sector_size, capture_length)
    return root, disk_size, capture_length, sha256.lower(), required_capacity


def _validate_compact_layout(path: Path, manifest: dict[str, Any], disk_size: int) -> None:
    source = manifest["source"]
    capture = manifest["capture"]
    layout_record = manifest["layout"]
    sector_size = source["sector_size"]
    with path.open("rb") as stream:
        actual = parse_mbr_layout(stream, disk_size=disk_size, sector_size=sector_size)
    if actual.capture_bytes != capture["length"]:
        raise GuardedImageError("compact image layout does not match the recorded capture length")
    if actual.disk_signature.casefold() != source["disk_signature"].casefold():
        raise GuardedImageError("compact image disk signature does not match its manifest")
    if actual.extended_start_lba != layout_record["extended_start_lba"]:
        raise GuardedImageError("compact image extended-partition start does not match")
    if actual.extended_sector_count != layout_record["extended_sector_count"]:
        raise GuardedImageError("compact image extended-partition size does not match")
    expected_partitions = layout_record["partitions"]
    actual_partitions = [partition.manifest_dict() for partition in actual.partitions]
    if actual_partitions != expected_partitions:
        raise GuardedImageError("compact image partitions do not match the manifest")


def preflight_image(
    image_path: str | os.PathLike[str],
    target_capacity: int,
    *,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> GuardedImagePlan:
    path = Path(image_path).resolve()
    if target_capacity <= 0:
        raise GuardedImageError("target capacity is unavailable")
    log = on_log or (lambda _line: None)
    lower_name = path.name.casefold()
    if lower_name.endswith(".iso"):
        raise GuardedImageError("Prepare this ISO through Browse in Multi Flash first.")

    if has_odin_magic(path):
        try:
            odin_source = preflight_odin_source(
                path,
                target_capacity,
                should_cancel=should_cancel,
                on_progress=on_progress,
                on_log=on_log,
            )
        except OdinRestoreSourceError as exc:
            raise GuardedImageError(str(exc)) from exc
        image_format = "odin-used-block" if odin_source.used_blocks else "odin-all-block"
        return GuardedImagePlan(
            path,
            odin_source.payload_path,
            image_format,
            odin_source.payload_size,
            odin_source.logical_size,
            odin_source.payload_sha256,
            temporary_source=True,
            source_file_bytes=odin_source.payload_size,
            odin_source=odin_source,
        )

    if not path.is_file():
        raise GuardedImageError(f"image does not exist: {path}")

    if lower_name.endswith(ARCHIVE_SUFFIX):
        try:
            manifest, digest, required_capacity = load_archive(path, target_capacity)
        except UsedBlockArchiveError as exc:
            raise GuardedImageError(str(exc)) from exc
        boot_bytes = sum(item["length"] for item in manifest["boot"]["regions"])
        used_bytes = boot_bytes + sum(
            item["length"]
            for partition in manifest["partitions"]
            if partition["action"] == "restore"
            for item in partition["ranges"]
        )
        log(f"Used-block archive validated: {used_bytes} exact source bytes, SHA-256 {digest}")
        return GuardedImagePlan(
            path,
            path,
            "used-block-archive",
            used_bytes,
            required_capacity,
            digest,
            source_file_bytes=path.stat().st_size,
            archive_manifest=manifest,
        )

    if lower_name.endswith(".compact.img"):
        manifest, disk_size, capture_length, recorded_sha, required_capacity = (
            _load_compact_manifest(path)
        )
        if path.stat().st_size != capture_length:
            raise GuardedImageError("compact image length does not match its manifest")
        if target_capacity < required_capacity:
            requirement = (
                "required compact root-plus-swap capacity"
                if manifest["schema_version"] == EXT4_MANIFEST_SCHEMA
                else "captured layout"
            )
            raise GuardedImageError(
                f"target capacity {target_capacity} is smaller than "
                f"{requirement} {required_capacity}"
            )
        with path.open("rb") as stream:
            digest, read_bytes = _hash_stream(
                stream,
                limit=capture_length,
                should_cancel=should_cancel,
                on_progress=on_progress,
                phase="preflight",
            )
        if digest != recorded_sha:
            raise GuardedImageError("compact image SHA-256 does not match its manifest")
        _validate_compact_layout(path, manifest, disk_size)
        log(f"Compact image validated: {read_bytes} bytes, SHA-256 {digest}")
        return GuardedImagePlan(
            path,
            path,
            "compact",
            capture_length,
            required_capacity,
            digest,
            manifest_path=compact_manifest_path(path),
        )

    if lower_name.endswith(".gz"):
        descriptor, temporary_name = tempfile.mkstemp(prefix="odinm-guarded-", suffix=".raw")
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        digest = hashlib.sha256()
        written = 0
        try:
            with (
                path.open("rb") as stored,
                gzip.GzipFile(fileobj=stored) as source,
                temporary_path.open("wb") as output,
            ):
                while True:
                    if should_cancel is not None and should_cancel():
                        raise GuardedImageError("image preflight was cancelled")
                    block = source.read(CHUNK_BYTES)
                    if not block:
                        break
                    written += len(block)
                    if written > target_capacity:
                        raise GuardedImageError(
                            "decompressed image is larger than the selected target"
                        )
                    output.write(block)
                    digest.update(block)
                    if on_progress:
                        on_progress("preflight", stored.tell(), path.stat().st_size)
                output.flush()
                os.fsync(output.fileno())
        except (OSError, EOFError, gzip.BadGzipFile, GuardedImageError) as exc:
            temporary_path.unlink(missing_ok=True)
            if isinstance(exc, GuardedImageError):
                raise
            raise GuardedImageError(f"compressed image preflight failed: {exc}") from exc
        if written <= 0 or written % MIN_SECTOR_BYTES:
            temporary_path.unlink(missing_ok=True)
            raise GuardedImageError("decompressed image length is empty or not 512-byte aligned")
        result = GuardedImagePlan(
            path, temporary_path, "gzip", written, written, digest.hexdigest(), True
        )
        log(f"Compressed image fully preflighted: {result.summary}")
        return result

    size = path.stat().st_size
    if size <= 0 or size % MIN_SECTOR_BYTES:
        raise GuardedImageError("raw image length is empty or not 512-byte aligned")
    if size > target_capacity:
        raise GuardedImageError(
            f"image ({size} bytes) is larger than target ({target_capacity} bytes)"
        )
    with path.open("rb") as stream:
        digest, _ = _hash_stream(
            stream,
            limit=size,
            should_cancel=should_cancel,
            on_progress=on_progress,
            phase="preflight",
        )
    log(f"Raw image preflighted: {size} bytes, SHA-256 {digest}")
    return GuardedImagePlan(path, path, "raw", size, size, digest)


def validate_source_unchanged(
    plan: GuardedImagePlan,
    *,
    on_progress: Callable[[str, int, int], None] | None = None,
) -> None:
    expected_size = plan.source_file_bytes or plan.write_bytes
    if not plan.source_path.is_file() or plan.source_path.stat().st_size != expected_size:
        raise GuardedImageError("preflighted image source changed or disappeared")
    with plan.source_path.open("rb") as stream:
        digest, _ = _hash_stream(
            stream,
            limit=expected_size,
            on_progress=on_progress,
            phase="source_check",
        )
    if digest != plan.sha256:
        raise GuardedImageError("preflighted image source changed after validation")
    if plan.odin_source is not None:
        try:
            validate_odin_source_unchanged(plan.odin_source)
        except OdinRestoreSourceError as exc:
            raise GuardedImageError(str(exc)) from exc


def validate_ready_to_write(
    plan: GuardedImagePlan,
    expected: DiskIdentity,
    store: ProtectedHardwareStore,
    *,
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory,
    image_disk_provider: Callable[[str], int] | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
) -> EligibilityDecision:
    validate_source_unchanged(plan, on_progress=on_progress)
    if image_disk_provider is not None:
        decision = revalidate_target(
            expected,
            store,
            image_path=str(plan.original_path),
            inventory_provider=inventory_provider,
            image_disk_provider=image_disk_provider,
        )
    else:
        decision = revalidate_target(
            expected,
            store,
            image_path=str(plan.original_path),
            inventory_provider=inventory_provider,
        )
    if not decision.eligible:
        raise GuardedRestoreError("target revalidation failed: " + "; ".join(decision.reasons))
    if decision.disk.size_bytes < plan.required_capacity:
        raise GuardedRestoreError("target no longer satisfies the image capacity requirement")
    return decision


def _flush_disk(disk) -> None:
    if os.name != "nt" or not ctypes.windll.kernel32.FlushFileBuffers(disk.h):
        raise OSError("FlushFileBuffers failed")


def _wait_for_partition_table(path: str, timeout_seconds: float = 12.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error = "partition table was not readable"
    while True:
        try:
            read_mbr_partitions_strict(path)
            return
        except PartitionReadError as exc:
            last_error = str(exc)
        if time.monotonic() >= deadline:
            raise GuardedRestoreError(last_error, target_not_trusted=True)
        time.sleep(0.5)


def _drive_letters(volumes: tuple[str, ...]) -> list[str]:
    return sorted({value[0].upper() for value in volumes if re.match(r"^[A-Za-z]:\\", value)})


def restore_and_verify(
    plan: GuardedImagePlan,
    expected: DiskIdentity,
    store: ProtectedHardwareStore,
    *,
    confirmed_disk_number: int,
    inventory_provider: Callable[[], list[DiskIdentity]] = query_windows_storage_inventory,
    image_disk_provider: Callable[[str], int] | None = None,
    disk_factory: Callable[..., Any] = pyimager.Win32Disk,
    volume_locker: Callable[..., list[Any]] = pyimager.lock_and_dismount_volumes,
    flush_disk: Callable[[Any], None] = _flush_disk,
    partition_waiter: Callable[[str], None] = _wait_for_partition_table,
    hash_config_provider: Callable[[], Any] = HashConfig,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    randomize_signature: bool = False,
    retain_volume_locks: bool = False,
    isolation: Any = None,
) -> GuardedRestoreResult:
    started = time.monotonic()
    log = on_log or (lambda _line: None)
    progress = on_progress or (lambda _phase, _done, _total: None)
    attached_signatures: set[int] = set()

    def inventory_for_write() -> list[DiskIdentity]:
        disks = inventory_provider()
        attached_signatures.update(disk.mbr_signature for disk in disks)
        return disks

    if confirmed_disk_number != expected.disk_number:
        raise GuardedRestoreError("typed confirmation does not match the selected disk number")
    decision = validate_ready_to_write(
        plan,
        expected,
        store,
        inventory_provider=inventory_for_write if randomize_signature else inventory_provider,
        image_disk_provider=image_disk_provider,
        on_progress=progress,
    )
    current = decision.disk
    raw_path = current.raw_device_path
    defer_windows_refresh = isolation is not None
    if isolation is not None:
        isolation.validate(current)
        if plan.image_format in {"used-block-archive", "odin-used-block"}:
            raise GuardedRestoreError(
                "Windows-isolated targets require a complete-disk/all-block image; "
                "used-block restore requires releasing Windows ownership for WSL"
            )

    if plan.image_format == "used-block-archive":
        return _restore_used_block_archive(
            plan,
            current,
            disk_factory=disk_factory,
            volume_locker=volume_locker,
            flush_disk=flush_disk,
            partition_waiter=partition_waiter,
            should_cancel=should_cancel,
            on_progress=progress,
            on_log=log,
            started=started,
        )
    if plan.image_format == "odin-used-block":
        return _restore_odin_used_blocks(
            plan,
            current,
            disk_factory=disk_factory,
            volume_locker=volume_locker,
            flush_disk=flush_disk,
            partition_waiter=partition_waiter,
            hash_config_provider=hash_config_provider,
            should_cancel=should_cancel,
            on_progress=progress,
            on_log=log,
            started=started,
        )

    with disk_factory(raw_path) as probe:
        if probe.size != current.size_bytes or probe.size < plan.required_capacity:
            raise GuardedRestoreError("target capacity changed before write access")
        if plan.write_bytes % probe.sector_size:
            raise GuardedRestoreError("image length is not aligned to the target sector size")

    locked = []
    bytes_written = 0
    cancelled = False

    def retain_locked_volumes() -> tuple[Any, ...]:
        nonlocal locked
        if not retain_volume_locks:
            return ()
        retained = tuple(locked)
        locked = []
        return retained

    try:
        if isolation is None:
            locked = volume_locker(_drive_letters(current.mounted_volumes), on_log=log)
        else:
            isolation.validate(current)
            log("Reusing the target's Confirm isolation; Windows volume locks stay held.")
        with plan.source_path.open("rb") as source, disk_factory(raw_path, write=True) as target:
            target.seek(0)
            while bytes_written < plan.write_bytes:
                if should_cancel is not None and should_cancel():
                    cancelled = True
                    break
                block = source.read(min(CHUNK_BYTES, plan.write_bytes - bytes_written))
                if not block:
                    raise GuardedRestoreError(
                        "short source read during write", target_not_trusted=True
                    )
                written = target.write(block)
                if written != len(block):
                    raise GuardedRestoreError("short target write", target_not_trusted=True)
                bytes_written += written
                progress("write", bytes_written, plan.write_bytes)
            flush_disk(target)
            if not cancelled and not defer_windows_refresh and not target.update_properties():
                raise GuardedRestoreError(
                    "Windows disk-property refresh failed", target_not_trusted=True
                )

        if cancelled:
            return GuardedRestoreResult(
                bytes_written,
                plan.sha256,
                "",
                False,
                True,
                bytes_written > 0,
                time.monotonic() - started,
                retained_volume_locks=retain_locked_volumes(),
            )
        if bytes_written != plan.write_bytes:
            raise GuardedRestoreError("write length was incomplete", target_not_trusted=True)

        try:
            partition_waiter(raw_path)
        except GuardedRestoreError:
            raise
        except Exception as exc:
            raise GuardedRestoreError(
                f"partition table did not become readable: {exc}", target_not_trusted=True
            ) from exc
        target_hash = hashlib.sha256()
        verified_bytes = 0
        verified_sector = b""
        with disk_factory(raw_path) as target:
            target.seek(0)
            while verified_bytes < plan.write_bytes:
                if should_cancel is not None and should_cancel():
                    cancelled = True
                    break
                block = target.read(min(CHUNK_BYTES, plan.write_bytes - verified_bytes))
                if not block:
                    raise GuardedRestoreError(
                        "short target read during verification", target_not_trusted=True
                    )
                if randomize_signature and verified_bytes == 0:
                    verified_sector = block[:target.sector_size]
                target_hash.update(block)
                verified_bytes += len(block)
                progress("verify", verified_bytes, plan.write_bytes)
        if cancelled:
            return GuardedRestoreResult(
                bytes_written,
                plan.sha256,
                target_hash.hexdigest(),
                False,
                True,
                True,
                time.monotonic() - started,
                retained_volume_locks=retain_locked_volumes(),
            )
        target_digest = target_hash.hexdigest()
        if verified_bytes != plan.write_bytes or target_digest != plan.sha256:
            raise GuardedRestoreError(
                "mandatory target read-back SHA-256 mismatch", target_not_trusted=True
            )
        log(f"Mandatory read-back verification passed: SHA-256 {target_digest}")
        policy_passed = _configured_policy_checks(
            plan,
            raw_path,
            disk_factory=disk_factory,
            hash_config_provider=hash_config_provider,
            should_cancel=should_cancel,
            on_progress=progress,
            on_log=log,
        )
        if not policy_passed or (should_cancel is not None and should_cancel()):
            return GuardedRestoreResult(
                bytes_written,
                plan.sha256,
                target_digest,
                True,
                True,
                True,
                time.monotonic() - started,
                retained_volume_locks=retain_locked_volumes(),
            )
        signature_randomized = False
        if isolation is not None:
            isolation.validate(current)
        if randomize_signature:
            _randomize_locked_disk_signature(
                raw_path,
                verified_sector=verified_sector,
                attached_signatures=attached_signatures,
                disk_factory=disk_factory,
                flush_disk=flush_disk,
                log=log,
            )
            signature_randomized = True
            log("Disk signature randomized while the verified volume lock remained held.")
        elif defer_windows_refresh:
            with disk_factory(raw_path, write=True) as target:
                if not target.update_properties():
                    raise GuardedRestoreError(
                        "Windows disk-property refresh failed", target_not_trusted=True
                    )
        if defer_windows_refresh:
            log("Windows disk-property refresh completed after verification.")
        if retain_volume_locks:
            log("Completed target remains locked until physical removal or application exit.")
        return GuardedRestoreResult(
            bytes_written,
            plan.sha256,
            target_digest,
            True,
            False,
            False,
            time.monotonic() - started,
            signature_randomized,
            retain_locked_volumes(),
        )
    except GuardedRestoreError as exc:
        exc.retained_volume_locks = retain_locked_volumes()
        raise
    except Exception as exc:
        raise GuardedRestoreError(
            str(exc),
            target_not_trusted=bytes_written > 0,
            retained_volume_locks=retain_locked_volumes(),
        ) from exc
    finally:
        release_volume_locks(locked)


def _restore_odin_used_blocks(
    plan: GuardedImagePlan,
    current: DiskIdentity,
    *,
    disk_factory: Callable[..., Any],
    volume_locker: Callable[..., list[Any]],
    flush_disk: Callable[[Any], None],
    partition_waiter: Callable[[str], None],
    hash_config_provider: Callable[[], Any],
    should_cancel: Callable[[], bool] | None,
    on_progress: Callable[[str, int, int], None],
    on_log: Callable[[str], None],
    started: float,
) -> GuardedRestoreResult:
    source = plan.odin_source
    if source is None or not source.used_blocks:
        raise GuardedRestoreError("used-block ODIN restore metadata is unavailable")
    raw_path = current.raw_device_path
    changed = False
    locked: list[Any] = []
    try:
        with disk_factory(raw_path) as probe:
            if probe.size != current.size_bytes or probe.size < source.logical_size:
                raise GuardedRestoreError("target capacity changed before ODIN restore")
            if any(
                offset % probe.sector_size or length % probe.sector_size
                for offset, length in source.allocated_ranges
            ):
                raise GuardedRestoreError(
                    "ODIN allocated ranges are not aligned to the target sector size"
                )
        if hash_config_provider().get_enabled_partitions(str(plan.original_path)):
            raise GuardedRestoreError(
                "configured whole-disk or partition hashes cannot be applied safely "
                "to a used-block ODIN restore"
            )
        if should_cancel is not None and should_cancel():
            return GuardedRestoreResult(
                0, plan.sha256, "", False, True, False, time.monotonic() - started
            )
        locked = volume_locker(_drive_letters(current.mounted_volumes), on_log=on_log)
        with disk_factory(raw_path, write=True) as target:
            written, cancelled = write_payload_ranges(
                source,
                target,
                should_cancel=should_cancel,
                on_progress=on_progress,
            )
            changed = written > 0
            flush_disk(target)
            if not cancelled and not target.update_properties():
                raise GuardedRestoreError(
                    "Windows disk-property refresh failed", target_not_trusted=True
                )
        for volume in locked:
            volume.unlock()
            volume.close()
        locked = []
        if cancelled:
            return GuardedRestoreResult(
                written,
                plan.sha256,
                "",
                False,
                True,
                changed,
                time.monotonic() - started,
            )
        if written != source.payload_size:
            raise GuardedRestoreError("ODIN range write was incomplete", target_not_trusted=True)
        partition_waiter(raw_path)
        with disk_factory(raw_path) as target:
            target_digest, verified, cancelled = verify_payload_ranges(
                source,
                target,
                should_cancel=should_cancel,
                on_progress=on_progress,
            )
        if cancelled:
            return GuardedRestoreResult(
                written,
                plan.sha256,
                target_digest,
                False,
                True,
                True,
                time.monotonic() - started,
            )
        if verified != source.payload_size or target_digest != source.payload_sha256:
            raise GuardedRestoreError(
                "mandatory ODIN allocated-range SHA-256 mismatch",
                target_not_trusted=True,
            )
        on_log(f"Mandatory ODIN allocated-range read-back passed: SHA-256 {target_digest}")
        return GuardedRestoreResult(
            written,
            plan.sha256,
            target_digest,
            True,
            False,
            False,
            time.monotonic() - started,
        )
    except OdinRestoreOperationError as exc:
        raise GuardedRestoreError(
            str(exc), target_not_trusted=exc.target_not_trusted or changed
        ) from exc
    except GuardedRestoreError:
        raise
    except Exception as exc:
        raise GuardedRestoreError(str(exc), target_not_trusted=changed) from exc
    finally:
        for volume in locked:
            volume.unlock()
            volume.close()


def _restore_used_block_archive(
    plan: GuardedImagePlan,
    current: DiskIdentity,
    *,
    disk_factory: Callable[..., Any],
    volume_locker: Callable[..., list[Any]],
    flush_disk: Callable[[Any], None],
    partition_waiter: Callable[[str], None],
    should_cancel: Callable[[], bool] | None,
    on_progress: Callable[[str, int, int], None],
    on_log: Callable[[str], None],
    started: float,
) -> GuardedRestoreResult:
    manifest = plan.archive_manifest
    if manifest is None:
        raise GuardedRestoreError("used-block archive manifest is unavailable")
    raw_path = current.raw_device_path
    cancel = should_cancel or (lambda: False)
    changed = False
    locked: list[Any] = []
    extracted = Path(tempfile.mkdtemp(prefix="odinm-used-block-restore-"))
    shutil.rmtree(extracted)
    try:
        if cancel():
            return GuardedRestoreResult(
                0, plan.sha256, "", False, True, False, time.monotonic() - started
            )
        extract_archive(plan.source_path, extracted, manifest)
        boot = manifest["boot"]
        boot_bytes = sum(item["length"] for item in boot["regions"])
        with disk_factory(raw_path) as probe:
            if probe.size != current.size_bytes or probe.size < plan.required_capacity:
                raise GuardedRestoreError("target capacity changed before archive restore")
            if probe.sector_size != 512:
                raise GuardedRestoreError(
                    "used-block archive restore requires 512-byte target sectors"
                )

        locked = volume_locker(_drive_letters(current.mounted_volumes), on_log=on_log)
        with (
            (extracted / boot["member"]).open("rb") as source,
            disk_factory(raw_path, write=True) as target,
        ):
            written = 0
            for region in boot["regions"]:
                source.seek(region["member_offset"])
                target.seek(region["offset"])
                remaining = region["length"]
                while remaining:
                    if cancel():
                        return GuardedRestoreResult(
                            written,
                            plan.sha256,
                            "",
                            False,
                            True,
                            changed,
                            time.monotonic() - started,
                        )
                    block = source.read(min(CHUNK_BYTES, remaining))
                    if not block:
                        raise GuardedRestoreError(
                            "short MBR-layout read during archive restore",
                            target_not_trusted=changed,
                        )
                    count = target.write(block)
                    if count != len(block):
                        raise GuardedRestoreError("short MBR-layout write", target_not_trusted=True)
                    changed = True
                    written += count
                    remaining -= count
                    on_progress("write", written, plan.write_bytes)
            flush_disk(target)
            if not target.update_properties():
                raise GuardedRestoreError(
                    "Windows disk-property refresh failed", target_not_trusted=True
                )
        for volume in locked:
            volume.unlock()
            volume.close()
        locked = []
        partition_waiter(raw_path)
        restore_partition_payloads(
            raw_path,
            manifest,
            extracted,
            should_cancel=should_cancel,
            on_progress=lambda pct: on_progress(
                "write",
                boot_bytes + int((plan.write_bytes - boot_bytes) * pct / 100),
                plan.write_bytes,
            ),
            on_log=on_log,
        )
        changed = True
        partition_waiter(raw_path)
        with disk_factory(raw_path) as target:
            target_digest, verified_bytes = verify_target_ranges(
                target,
                manifest,
                should_cancel=cancel,
                on_progress=lambda pct: on_progress("verify", pct, 100),
            )
        if target_digest != manifest["range_hashes"]["canonical_sha256"]:
            raise GuardedRestoreError(
                "mandatory allocated-range SHA-256 mismatch", target_not_trusted=True
            )
        on_log(f"Mandatory boot and allocated-range read-back passed: SHA-256 {target_digest}")
        return GuardedRestoreResult(
            verified_bytes,
            plan.sha256,
            target_digest,
            True,
            False,
            False,
            time.monotonic() - started,
        )
    except UsedBlockArchiveCancelled:
        return GuardedRestoreResult(
            0, plan.sha256, "", False, True, changed, time.monotonic() - started
        )
    except GuardedRestoreError:
        raise
    except Exception as exc:
        raise GuardedRestoreError(str(exc), target_not_trusted=changed) from exc
    finally:
        for volume in locked:
            volume.unlock()
            volume.close()
        shutil.rmtree(extracted, ignore_errors=True)


class GuardedRestoreWorker:
    def __init__(
        self,
        root,
        plan: GuardedImagePlan,
        disk: DiskIdentity,
        store: ProtectedHardwareStore,
        on_progress: Callable[[str, int], None],
        on_log: Callable[[str], None],
        on_done: Callable[[CloneStatus], None],
        *,
        restore_provider: Callable[..., GuardedRestoreResult] = restore_and_verify,
    ):
        self._root = root
        self.plan = plan
        self.disk = disk
        self.store = store
        self._on_progress = on_progress
        self._on_log = on_log
        self._on_done = on_done
        self._restore_provider = restore_provider
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self.status = CloneStatus.IDLE
        self.result: GuardedRestoreResult | None = None
        self.error: Exception | None = None

    def start(self) -> None:
        if self.status == CloneStatus.RUNNING:
            return
        self.status = CloneStatus.RUNNING
        self._cancel.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._cancel.set()

    def _run(self) -> None:
        try:
            self.result = self._restore_provider(
                self.plan,
                self.disk,
                self.store,
                confirmed_disk_number=self.disk.disk_number,
                should_cancel=self._cancel.is_set,
                on_progress=self._progress,
                on_log=lambda line: self._call(self._on_log, line),
            )
            status = CloneStatus.STOPPED if self.result.cancelled else CloneStatus.DONE
        except Exception as exc:  # surfaced verbatim in the guarded copyable log
            self.error = exc
            status = CloneStatus.FAILED
        finally:
            self.plan.cleanup()
        self.status = status
        self._call(self._on_done, status)

    def _progress(self, phase: str, done: int, total: int) -> None:
        percent = int(done * 100 / total) if total else 0
        self._call(self._on_progress, phase, percent)

    def _call(self, callback, *args) -> None:
        try:
            self._root.after(0, callback, *args)
        except Exception:
            pass


class MultiFlashNativeRestoreWorker:
    """Run native guarded preflight/restore for one confirmed removable slot."""

    def __init__(
        self,
        root,
        disk_number: int,
        image_path: str,
        on_progress: Callable[[int], None],
        on_log: Callable[[str], None],
        on_done: Callable[[CloneStatus], None],
        *,
        on_phase: Callable[[str], None] | None = None,
        expected_size: int = 0,
        expected_serial: str = "",
        expected_model: str = "",
        randomize_signature: bool = True,
        retain_volume_locks: bool = False,
        isolation: Any = None,
        store: ProtectedHardwareStore | None = None,
        target_provider: Callable[..., DiskIdentity] = resolve_multi_flash_target,
        partition_policy_provider: Callable[[str], tuple[int, ...]] = (
            require_partition_hash_policy
        ),
        preflight_provider: Callable[..., GuardedImagePlan] = preflight_image,
        restore_provider: Callable[..., GuardedRestoreResult] = restore_and_verify,
    ):
        self._root = root
        self._disk_number = disk_number
        self._image_path = image_path
        self._expected_size = expected_size
        self._expected_serial = expected_serial
        self._expected_model = expected_model
        self.preserves_disk_signature = is_prepared_iso_image(image_path)
        self._randomize_signature = randomize_signature and not self.preserves_disk_signature
        self._retain_volume_locks = retain_volume_locks
        self._isolation = isolation
        self._store = store or ProtectedHardwareStore()
        self._target_provider = target_provider
        self._partition_policy_provider = partition_policy_provider
        self._preflight_provider = preflight_provider
        self._restore_provider = restore_provider
        self._on_progress = on_progress
        self._on_phase = on_phase
        self._on_log = on_log
        self._on_done = on_done
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_phase = ""
        self.status = CloneStatus.IDLE
        self.result: GuardedRestoreResult | None = None
        self.error: Exception | None = None
        self._retained_volume_locks: list[Any] = []

    @property
    def has_retained_locks(self) -> bool:
        return bool(self._retained_volume_locks) or bool(
            self._isolation is not None and self._isolation.active
        )

    def release_retained_locks(self) -> None:
        locks = self._retained_volume_locks
        self._retained_volume_locks = []
        release_volume_locks(locks)
        if self._isolation is not None:
            self._isolation.close()

    def start(self) -> None:
        if self.status == CloneStatus.RUNNING:
            return
        self.status = CloneStatus.RUNNING
        self._cancel.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._cancel.set()

    def _run(self) -> None:
        plan: GuardedImagePlan | None = None
        try:
            if self.preserves_disk_signature:
                self._fire_log("Prepared ISO image will be verified byte-for-byte and kept intact.")
            else:
                partitions = self._partition_policy_provider(self._image_path)
                self._fire_log(
                    "Required partition verification configured for: "
                    + ", ".join(str(number) for number in partitions)
                )
            disk = self._target_provider(
                self._disk_number,
                self._image_path,
                self._store,
                expected_size=self._expected_size,
                expected_serial=self._expected_serial,
                expected_model=self._expected_model,
            )
            self._fire_log(f"Target revalidated: {disk.description}")
            plan = self._preflight_provider(
                self._image_path,
                disk.size_bytes,
                should_cancel=self._cancel.is_set,
                on_progress=self._progress,
                on_log=self._fire_log,
            )
            if self._cancel.is_set():
                self.status = CloneStatus.STOPPED
                return
            if self.preserves_disk_signature and plan.image_format != "raw":
                raise GuardedRestoreError("A prepared ISO must be a raw USB disk image.")
            self._fire_log(f"Preflight passed: {plan.summary}")
            if self._retain_volume_locks and plan.image_format in {
                "odin-used-block",
                "used-block-archive",
            }:
                raise GuardedRestoreError(
                    "Keep completed disks locked requires a complete-disk/all-block "
                    "image; used-block restore must release Windows ownership for WSL"
                )
            self._progress("source_check", 0, 0)
            self.result = self._restore_provider(
                plan,
                disk,
                self._store,
                confirmed_disk_number=disk.disk_number,
                should_cancel=self._cancel.is_set,
                on_progress=self._progress,
                on_log=self._fire_log,
                randomize_signature=self._randomize_signature,
                retain_volume_locks=self._retain_volume_locks,
                isolation=self._isolation,
            )
            self._retained_volume_locks = list(self.result.retained_volume_locks)
            self.status = (
                CloneStatus.STOPPED if self.result.cancelled else CloneStatus.DONE
            )
            if self.result.verified:
                self._fire_log(
                    f"Native restore wrote and verified {self.result.bytes_written} bytes."
                )
        except Exception as exc:
            self.error = exc
            self._retained_volume_locks = list(getattr(exc, "retained_volume_locks", ()))
            unsafe = bool(getattr(exc, "target_not_trusted", False))
            if self._cancel.is_set() and not unsafe:
                self.status = CloneStatus.STOPPED
                self._fire_log("Native restore cancelled before the target changed.")
            else:
                self.status = CloneStatus.FAILED
                suffix = " Target may be partial or unverified." if unsafe else ""
                self._fire_log(f"Native restore failed: {type(exc).__name__}: {exc}.{suffix}")
        finally:
            if plan is not None:
                plan.cleanup()
            self._call(self._on_done, self.status)

    def _progress(self, phase: str, done: int, total: int) -> None:
        if phase != self._last_phase:
            self._last_phase = phase
            if self._on_phase is not None:
                self._call(self._on_phase, phase)
            self._call(self._on_progress, 0)
            self._fire_log(f"{phase.replace('_', ' ').title()} started.")
        percent = int(done * 100 / total) if total else 0
        self._call(self._on_progress, percent)

    def _fire_log(self, line: str) -> None:
        self._call(self._on_log, line)

    def _call(self, callback, *args) -> None:
        try:
            self._root.after(0, callback, *args)
        except Exception:
            pass


class GuardedRestoreCoordinator:
    def __init__(
        self,
        root,
        window,
        *,
        store: ProtectedHardwareStore | None = None,
        worker_factory: Callable[..., GuardedRestoreWorker] = GuardedRestoreWorker,
    ):
        self._root = root
        self._window = window
        self._store = store or ProtectedHardwareStore()
        self._worker_factory = worker_factory
        self.worker: GuardedRestoreWorker | None = None

    @property
    def busy(self) -> bool:
        return self.worker is not None and self.worker.status == CloneStatus.RUNNING

    def prepare(self, disk: DiskIdentity, plan: GuardedImagePlan) -> None:
        if self.busy:
            plan.cleanup()
            self._window.guarded_log("[Guarded] A restore is already active.", warning=True)
            return
        worker = self._worker_factory(
            self._root,
            plan,
            disk,
            self._store,
            self._window.guarded_set_progress,
            lambda line: self._window.guarded_log(f"[PyImager] {line}"),
            self._done,
        )
        self.worker = worker
        self._window.guarded_log(f"[Guarded] Starting verified restore to Disk {disk.disk_number}.")
        worker.start()

    def stop(self) -> None:
        if self.busy and self.worker is not None:
            self._window.guarded_log("[Guarded] Stop requested; waiting for the chunk boundary.")
            self.worker.stop()

    def _done(self, status: CloneStatus) -> None:
        worker = self.worker
        if worker is None:
            return
        if status == CloneStatus.DONE and worker.result is not None and worker.result.verified:
            message = (
                f"[Guarded] SUCCESS: wrote and verified {worker.result.bytes_written} bytes "
                f"on Disk {worker.disk.disk_number}."
            )
            self._window.guarded_finish_attempt(message)
        elif status == CloneStatus.STOPPED:
            partial = bool(worker.result and worker.result.target_not_trusted)
            message = (
                "[Guarded] CANCELLED: target is incomplete or not fully verified; "
                "recover it or perform a complete reflash."
                if partial
                else "[Guarded] Cancelled before the target was changed."
            )
            self._window.guarded_finish_attempt(message, warning=partial)
        else:
            error = worker.error or GuardedRestoreError("guarded restore failed")
            unsafe = bool(getattr(error, "target_not_trusted", True))
            message = f"[Guarded] FAILED: {error}"
            if unsafe:
                message += " Target may be partial or unverified; recover it or reflash completely."
            self._window.guarded_finish_attempt(message, warning=True)
        self.worker = None
