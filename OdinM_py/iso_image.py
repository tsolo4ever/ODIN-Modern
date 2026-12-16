"""Prepare a USB disk image from an ISO without opening a physical target."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    import pycdlib

SECTOR_BYTES = 512
MIB = 1024**2
GIB = 1024**3
PARTITION_OFFSET = MIB
CLUSTER_BYTES = 4096
CHUNK_BYTES = 4 * MIB
FAT32_MAX_FILE = 2**32 - 1
EFI_LOADERS = {"bootx64.efi", "bootaa64.efi", "bootia32.efi"}
WINDOWS_WIM = "sources/install.wim"
USB_IMAGE_SUFFIX = ".usb.img"


class IsoImageError(RuntimeError):
    pass


class IsoPreparationCancelled(IsoImageError):
    pass


def is_prepared_iso_image(path: str | os.PathLike[str]) -> bool:
    return Path(path).name.casefold().endswith(USB_IMAGE_SUFFIX)


def inspect_iso(path: Path) -> tuple[bool, bool]:
    """Return whether an ISO has a USB disk layout and an El Torito boot record."""
    descriptors = set()
    optical_boot = False
    with path.open("rb") as image:
        mbr = image.read(SECTOR_BYTES)
        gpt_header = image.read(8) == b"EFI PART"
        image.seek(16 * 2048)
        for _ in range(64):
            descriptor = image.read(2048)
            if len(descriptor) != 2048:
                break
            identifier = descriptor[1:6]
            descriptors.add(identifier)
            if identifier == b"CD001" and descriptor[0] == 0:
                optical_boot |= descriptor[7:39].rstrip(b"\x00 ") == b"EL TORITO SPECIFICATION"
    if not descriptors.intersection({b"CD001", b"NSR02", b"NSR03"}):
        raise IsoImageError("The file does not contain an ISO 9660 or UDF volume.")

    size = path.stat().st_size
    if mbr[510:512] != b"\x55\xaa" or size % SECTOR_BYTES:
        return False, optical_boot
    sectors = size // SECTOR_BYTES
    for offset in range(446, 510, 16):
        status, kind = mbr[offset], mbr[offset + 4]
        first, count = struct.unpack_from("<II", mbr, offset + 8)
        if status in (0, 0x80) and kind and count and first + count <= sectors:
            if kind != 0xEE or gpt_header:
                return True, optical_boot
    return False, optical_boot


def _check_cancel(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise IsoPreparationCancelled("ISO preparation cancelled.")


def _copy_file(source: Path, destination: Path, cancelled: Callable[[], bool]) -> None:
    with source.open("rb") as input_file, destination.open("xb") as output_file:
        while block := input_file.read(CHUNK_BYTES):
            _check_cancel(cancelled)
            output_file.write(block)


FileExtents = list[tuple[int, int]]


def _output_name(name: str, namespace: str) -> str:
    if namespace == "iso_path":
        name = name.rsplit(";", 1)[0].removesuffix(".")
    if (
        not name
        or name.endswith((".", " "))
        or PureWindowsPath(name).is_reserved()
        or any(ord(character) < 32 or character in '<>:"/\\|?*' for character in name)
    ):
        raise IsoImageError(f"The ISO contains a filename Windows cannot write: {name!r}")
    return name


def _read_tree(
    iso: pycdlib.PyCdlib, image_size: int, cancelled: Callable[[], bool]
) -> tuple[list[Path], dict[Path, FileExtents]]:
    if iso.has_udf():
        namespace = "udf_path"
    elif iso.has_joliet():
        namespace = "joliet_path"
    elif iso.has_rock_ridge():
        namespace = "rr_path"
    else:
        namespace = "iso_path"
    directories: list[Path] = []
    files: dict[Path, FileExtents] = {}
    output_directories = {"/": Path()}
    seen: set[str] = set()
    for parent, dirnames, filenames in iso.walk(**{namespace: "/"}):
        _check_cancel(cancelled)
        parent_output = output_directories[parent]
        for name, is_directory in [(name, True) for name in dirnames] + [
            (name, False) for name in filenames
        ]:
            _check_cancel(cancelled)
            iso_path = parent.rstrip("/") + "/" + name
            relative = parent_output / _output_name(name, namespace)
            key = relative.as_posix().casefold()
            if key in seen:
                raise IsoImageError(f"The ISO has conflicting Windows filenames: {relative}")
            seen.add(key)
            if is_directory:
                directories.append(relative)
                output_directories[iso_path] = relative
                continue
            record = iso.get_record(**{namespace: iso_path})
            if record.is_symlink():
                raise IsoImageError(f"The ISO contains an unsupported link: {relative}")
            extents = iso.get_file_byte_extents(**{namespace: iso_path})
            if any(
                offset < 0 or length < 0 or offset + length > image_size
                for offset, length in extents
            ):
                raise IsoImageError(f"The ISO points outside the image for {relative}.")
            files[relative] = extents
    return directories, files


def _copy_iso_file(
    source: BinaryIO, extents: FileExtents, destination: Path, cancelled: Callable[[], bool]
) -> None:
    with destination.open("xb") as output:
        for offset, remaining in extents:
            source.seek(offset)
            while remaining:
                _check_cancel(cancelled)
                length = min(CHUNK_BYTES, remaining)
                block = source.read(length)
                if len(block) != length:
                    raise IsoImageError(
                        f"Short read while copying {destination.name} from the ISO."
                    )
                output.write(block)
                remaining -= length


def _select_layout(
    files: dict[Path, int], optical_boot: bool, files_only: bool
) -> tuple[str, Path | None]:
    names = {path.as_posix().casefold(): path for path in files}
    has_efi = any(f"efi/boot/{name}" in names for name in EFI_LOADERS)
    if files_only or (not has_efi and not optical_boot):
        return "exFAT", None
    if not has_efi:
        raise IsoImageError(
            "This ISO boots as an optical disc and has no USB boot layout. "
            "Choose Copy files only to make a data USB."
        )

    split_wim = None
    for path, size in files.items():
        if size > FAT32_MAX_FILE:
            if path == names.get(WINDOWS_WIM) and "sources/boot.wim" in names:
                split_wim = path
            else:
                raise IsoImageError(f"{path} exceeds FAT32's file size limit for UEFI media.")
    return "FAT32", split_wim


def _image_size(directories: list[Path], files: dict[Path, int], filesystem: str) -> int:
    files_bytes = sum(
        (size + CLUSTER_BYTES - 1) // CLUSTER_BYTES * CLUSTER_BYTES for size in files.values()
    )
    metadata_bytes = (len(directories) + len(files) // 32) * CLUSTER_BYTES
    total = files_bytes + metadata_bytes + files_bytes // 20 + 16 * MIB + PARTITION_OFFSET
    minimum = 320 * MIB if filesystem == "FAT32" else 64 * MIB
    size = max(minimum, (total + MIB - 1) // MIB * MIB)
    if filesystem == "FAT32" and size > 32 * GIB:
        raise IsoImageError("The files exceed the supported 32 GiB FAT32 image size.")
    if size >= 2040 * GIB:
        raise IsoImageError("The files exceed the supported MBR disk image size.")
    return size


def _fixed_vhd_footer(size: int) -> bytes:
    # Fixed VHD contains the raw sectors followed by this 512-byte footer.
    footer = bytearray(SECTOR_BYTES)
    sectors = min(size // SECTOR_BYTES, 65535 * 16 * 255)
    heads, track_sectors = 16, 255
    if sectors < 65535 * 16 * 63:
        track_sectors = 17
        heads = max(4, (sectors // track_sectors + 1023) // 1024)
        if heads > 16 or sectors // track_sectors >= heads * 1024:
            heads, track_sectors = 16, 31
        if sectors // track_sectors >= heads * 1024:
            heads, track_sectors = 16, 63
    geometry = (sectors // (heads * track_sectors) << 16) | (heads << 8) | track_sectors
    struct.pack_into(
        ">8sIIQI4sI4sQQIII16sB",
        footer,
        0,
        b"conectix",
        2,
        0x10000,
        2**64 - 1,
        int(time.time()) - 946684800,
        b"ODIN",
        0x10000,
        b"Wi2k",
        size,
        size,
        geometry,
        2,
        0,
        uuid.uuid4().bytes,
        0,
    )
    struct.pack_into(">I", footer, 64, ~sum(footer) & 0xFFFFFFFF)
    return bytes(footer)


def _create_vhd(path: Path, size: int, filesystem: str) -> None:
    mbr = bytearray(SECTOR_BYTES)
    mbr[440:444] = os.urandom(4)
    first = PARTITION_OFFSET // SECTOR_BYTES
    kind = 0x0C if filesystem == "FAT32" else 0x07
    status = 0x80 if filesystem == "FAT32" else 0
    struct.pack_into(
        "<B3sB3sII",
        mbr,
        446,
        status,
        b"\xfe\xff\xff",
        kind,
        b"\xfe\xff\xff",
        first,
        size // SECTOR_BYTES - first,
    )
    mbr[510:] = b"\x55\xaa"
    with path.open("xb") as image:
        image.write(mbr)
        image.seek(size)
        image.write(_fixed_vhd_footer(size))


def _windows_tool(relative: str) -> str:
    return str(Path(os.environ["SystemRoot"]) / "System32" / relative)


def _powershell(script: str, path: Path, **values: str) -> str:
    env = os.environ.copy()
    env.update({f"ODIN_ISO_{key}": value for key, value in values.items()})
    env["ODIN_ISO_PATH"] = str(path)
    command = (
        "$ErrorActionPreference = 'SilentlyContinue'; "
        "Import-Module (Join-Path $PSHOME 'Modules\\Storage\\Storage.psd1') | Out-Null; "
        "$ErrorActionPreference = 'Stop'; [Console]::OutputEncoding = [Text.Encoding]::UTF8; "
        + script
    )
    result = subprocess.run(
        [
            _windows_tool(r"WindowsPowerShell\v1.0\powershell.exe"),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            command,
        ],
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW,
        check=False,
    )
    if result.returncode:
        raise IsoImageError(
            result.stderr.strip() or result.stdout.strip() or "Windows Storage failed."
        )
    return result.stdout.strip()


def _dismount(path: Path) -> None:
    _powershell(
        "if ((Get-DiskImage -ImagePath $env:ODIN_ISO_PATH).Attached) { "
        "Dismount-DiskImage -ImagePath $env:ODIN_ISO_PATH | Out-Null }",
        path,
    )


@contextmanager
def _formatted_vhd(path: Path, filesystem: str) -> Iterator[Path]:
    try:
        root = _powershell(
            "Mount-DiskImage -ImagePath $env:ODIN_ISO_PATH -NoDriveLetter | Out-Null; "
            "$disk = @(Get-DiskImage -ImagePath $env:ODIN_ISO_PATH | Get-Disk); "
            "if ($disk.Count -ne 1 -or $disk[0].BusType -ne 'File Backed Virtual') "
            "{ throw 'The temporary disk did not resolve to a single file-backed VHD.' }; "
            "if ($disk[0].IsOffline) { $disk[0] | Set-Disk -IsOffline $false }; "
            "$partition = @($disk[0] | Get-Partition); "
            "if ($partition.Count -ne 1 -or $partition[0].Offset -ne 1048576) "
            "{ throw 'The temporary disk has an unexpected partition layout.' }; "
            "Format-Volume -Partition $partition[0] -FileSystem $env:ODIN_ISO_FS "
            "-AllocationUnitSize 4096 -NewFileSystemLabel $env:ODIN_ISO_LABEL -Confirm:$false | Out-Null; "
            "$partition[0] | Add-PartitionAccessPath -AssignDriveLetter; "
            "$volume = Get-DiskImage -ImagePath $env:ODIN_ISO_PATH | Get-Disk | Get-Partition | Get-Volume; "
            "if (-not $volume.DriveLetter) { throw 'The temporary volume has no drive letter.' }; "
            '"$($volume.DriveLetter):\\"',
            path,
            FS=filesystem,
            LABEL="WINSETUP" if filesystem == "FAT32" else "ISO DATA",
        )
        yield Path(root)
    finally:
        _dismount(path)


def _split_windows_wim(source: Path, destination: Path, cancelled: Callable[[], bool]) -> None:
    with subprocess.Popen(
        [
            _windows_tool("dism.exe"),
            "/English",
            "/Split-Image",
            f"/ImageFile:{source}",
            f"/SWMFile:{destination}",
            "/FileSize:3800",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as process:
        while True:
            try:
                output, _ = process.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if cancelled():
                    process.kill()
                    process.communicate()
                    _check_cancel(cancelled)
        if process.returncode:
            raise IsoImageError(f"DISM could not split install.wim.\n{output.strip()}")
    if not destination.is_file():
        raise IsoImageError("DISM did not create sources/install.swm.")


def _populate_disk(
    source: BinaryIO,
    target_root: Path,
    directories: list[Path],
    files: dict[Path, FileExtents],
    split_wim: Path | None,
    workspace: Path,
    cancelled: Callable[[], bool],
    report: Callable[[str], None],
) -> None:
    for relative in directories:
        _check_cancel(cancelled)
        (target_root / relative).mkdir()
    report("Copying files from the ISO…")
    for relative, extents in files.items():
        _check_cancel(cancelled)
        if relative != split_wim:
            _copy_iso_file(source, extents, target_root / relative, cancelled)
    if split_wim is not None:
        report("Splitting Windows install.wim for FAT32…")
        destination = (target_root / split_wim).with_suffix(".swm")
        if destination.exists():
            raise IsoImageError(
                "The ISO has both an oversized WIM and existing split install media."
            )
        staged_wim = workspace / "install.wim"
        _copy_iso_file(source, files[split_wim], staged_wim, cancelled)
        _split_windows_wim(staged_wim, destination, cancelled)


def prepare_iso_image(
    source: Path,
    destination: Path,
    *,
    files_only: bool,
    cancelled: Callable[[], bool],
    report: Callable[[str], None],
) -> str:
    """Publish a complete .img only after preparation and dismount succeed."""
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if not is_prepared_iso_image(destination) or destination == source:
        raise IsoImageError(f"Choose an output filename ending in {USB_IMAGE_SUFFIX}.")
    _check_cancel(cancelled)
    hybrid, optical_boot = inspect_iso(source)
    with tempfile.TemporaryDirectory(prefix="odin-iso-", dir=destination.parent) as directory:
        workspace = Path(directory)
        raw = workspace / "prepared.img"
        if hybrid and not files_only:
            report("Copying the hybrid ISO's existing disk layout…")
            if source.stat().st_size > shutil.disk_usage(workspace).free:
                raise IsoImageError("There is insufficient space for the prepared image.")
            _copy_file(source, raw, cancelled)
            description = "Hybrid ISO disk image"
        else:
            import pycdlib

            report("Reading files in the ISO…")
            with source.open("rb") as source_file:
                iso = pycdlib.PyCdlib()
                iso.open_fp(source_file)
                try:
                    directories, files = _read_tree(
                        iso, os.fstat(source_file.fileno()).st_size, cancelled
                    )
                finally:
                    iso.close()
                sizes = {
                    path: sum(length for _, length in extents) for path, extents in files.items()
                }
                filesystem, split_wim = _select_layout(sizes, optical_boot, files_only)
                size = _image_size(directories, sizes, filesystem)
                required_space = size + SECTOR_BYTES + (sizes[split_wim] if split_wim else 0)
                if required_space > shutil.disk_usage(workspace).free:
                    raise IsoImageError("There is insufficient space for the prepared image.")
                _check_cancel(cancelled)
                report(f"Preparing a temporary {filesystem} disk image…")
                vhd = workspace / "prepared.vhd"
                _create_vhd(vhd, size, filesystem)
                with _formatted_vhd(vhd, filesystem) as target_root:
                    _populate_disk(
                        source_file,
                        target_root,
                        directories,
                        files,
                        split_wim,
                        workspace,
                        cancelled,
                        report,
                    )
                report("Finalizing the USB disk image…")
                with vhd.open("r+b") as image:
                    image.truncate(size)
                vhd.rename(raw)
            description = (
                "UEFI USB disk image" if filesystem == "FAT32" else "exFAT data disk image"
            )
        _check_cancel(cancelled)
        raw.replace(destination)
    return description
