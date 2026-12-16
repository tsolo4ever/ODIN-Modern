"""Test ISO preparation and restore routing without opening a physical disk."""

import io
import struct
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import pycdlib

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clone_worker import CloneStatus  # noqa: E402
from guarded_restore import (  # noqa: E402
    GuardedImageError,
    MultiFlashNativeRestoreWorker,
    preflight_image,
    requires_native_restore,
)
from iso_image import (  # noqa: E402
    FAT32_MAX_FILE,
    MIB,
    IsoImageError,
    IsoPreparationCancelled,
    _create_vhd,
    _select_layout,
    inspect_iso,
    prepare_iso_image,
)


def iso_fixture(*, hybrid=False, optical_boot=False, udf=False):
    image = bytearray(64 * 2048)
    image[16 * 2048 : 16 * 2048 + 7] = b"\x00NSR03\x01" if udf else b"\x01CD001\x01"
    if optical_boot:
        boot_record = 17 * 2048
        image[boot_record : boot_record + 7] = b"\x00CD001\x01"
        image[boot_record + 7 : boot_record + 30] = b"EL TORITO SPECIFICATION"
    if hybrid:
        image[510:512] = b"\x55\xaa"
        struct.pack_into("<B3xB3xII", image, 446, 0x80, 0x17, 0, len(image) // 512)
    return bytes(image)


class IsoPreparationTests(unittest.TestCase):
    def test_iso_9660_udf_and_el_torito_probes(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "media.iso"
            for options, expected in (
                ({}, (False, False)),
                ({"udf": True}, (False, False)),
                ({"hybrid": True, "optical_boot": True}, (True, True)),
                ({"optical_boot": True}, (False, True)),
            ):
                source.write_bytes(iso_fixture(**options))
                self.assertEqual(inspect_iso(source), expected)
            source.write_bytes(b"Not an ISO")
            with self.assertRaisesRegex(IsoImageError, "ISO 9660 or UDF"):
                inspect_iso(source)

    def test_hybrid_copy_keeps_every_byte_and_cancels_without_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "hybrid.iso"
            output = Path(folder) / "hybrid.usb.img"
            image = iso_fixture(hybrid=True)
            source.write_bytes(image)
            with patch("iso_image._formatted_vhd", side_effect=AssertionError("formatted hybrid")):
                description = prepare_iso_image(
                    source,
                    output,
                    files_only=False,
                    cancelled=lambda: False,
                    report=lambda _: None,
                )
                self.assertEqual(description, "Hybrid ISO disk image")
                self.assertEqual(output.read_bytes(), image)
                with self.assertRaises(IsoPreparationCancelled):
                    prepare_iso_image(
                        source,
                        output,
                        files_only=False,
                        cancelled=Mock(side_effect=[False, True]),
                        report=lambda _: None,
                    )
                self.assertEqual(output.read_bytes(), image)
                self.assertEqual(set(Path(folder).iterdir()), {source, output})

    def test_staging_copies_data_tree_and_removes_vhd_footer(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "data.iso"
            output = root / "data.usb.img"
            target_root = root / "output"
            target_root.mkdir()
            relative = Path("Documents") / "Résumé.txt"
            iso = pycdlib.PyCdlib()
            iso.new(udf="2.60")
            try:
                iso.add_directory(iso_path="/DOCUMENT", udf_path="/Documents")
                iso.add_fp(
                    io.BytesIO(b"sample data"),
                    11,
                    iso_path="/RESUME.TXT;1",
                    udf_path="/" + relative.as_posix(),
                )
                iso.write(str(source))
            finally:
                iso.close()

            @contextmanager
            def fake_format(vhd, filesystem):
                self.assertEqual(filesystem, "exFAT")
                with vhd.open("rb") as backing:
                    backing.seek(-512, 2)
                    self.assertEqual(backing.read(8), b"conectix")
                yield target_root

            with patch("iso_image._formatted_vhd", side_effect=fake_format):
                self.assertEqual(
                    prepare_iso_image(
                        source,
                        output,
                        files_only=False,
                        cancelled=lambda: False,
                        report=lambda _: None,
                    ),
                    "exFAT data disk image",
                )
            self.assertEqual((target_root / relative).read_bytes(), b"sample data")
            self.assertEqual(output.stat().st_size, 64 * MIB)
            with output.open("rb") as image:
                mbr = image.read(512)
                image.seek(-512, 2)
                self.assertNotEqual(image.read(8), b"conectix")
            self.assertEqual(mbr[450], 0x07)
            self.assertEqual(mbr[510:], b"\x55\xaa")

    def test_windows_uefi_wim_split_and_optical_only(self):
        loader = Path("EFI/Boot/BOOTX64.EFI")
        wim = Path("Sources/Install.wim")
        files = {loader: 512, Path("Sources/boot.wim"): MIB, wim: FAT32_MAX_FILE + 1}
        self.assertEqual(_select_layout(files, True, False), ("FAT32", wim))
        self.assertEqual(_select_layout(files, True, True), ("exFAT", None))
        with self.assertRaisesRegex(IsoImageError, "optical disc"):
            _select_layout({Path("SETUP.EXE"): 512}, True, False)
        with self.assertRaisesRegex(IsoImageError, "FAT32"):
            _select_layout({loader: 512, Path("large.bin"): FAT32_MAX_FILE + 1}, False, False)

    def test_fixed_vhd_partition_and_footer_checksum(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.vhd"
            _create_vhd(path, 320 * MIB, "FAT32")
            with path.open("rb") as image:
                mbr = image.read(512)
                image.seek(-512, 2)
                footer = bytearray(image.read(512))
            self.assertEqual(mbr[450], 0x0C)
            self.assertEqual(struct.unpack_from("<II", mbr, 454), (2048, 653312))
            self.assertEqual(footer[:8], b"conectix")
            self.assertEqual(struct.unpack_from(">Q", footer, 48)[0], 320 * MIB)
            checksum = struct.unpack_from(">I", footer, 64)[0]
            footer[64:68] = bytes(4)
            self.assertEqual(checksum, ~sum(footer) & 0xFFFFFFFF)

    def test_prepared_image_uses_existing_target_checks_and_preserves_all_bytes(self):
        self.assertTrue(requires_native_restore("setup.usb.img"))
        with self.assertRaisesRegex(GuardedImageError, "Prepare this ISO"):
            preflight_image("setup.iso", 1024 * MIB)
        callbacks = Mock()
        root = Mock()
        root.after.side_effect = lambda delay, fn, *args: fn(*args)
        disk = Mock(disk_number=7)
        probe = Mock(return_value=disk)
        preflight = Mock(return_value=Mock(image_format="raw"))
        policy = Mock(side_effect=AssertionError("signature mutation policy was invoked"))
        restore = Mock(return_value=Mock(verified=True, cancelled=False, retained_volume_locks=()))
        isolation = Mock()
        worker = MultiFlashNativeRestoreWorker(
            root,
            7,
            "setup.usb.img",
            callbacks.progress,
            callbacks.log,
            callbacks.done,
            target_provider=probe,
            preflight_provider=preflight,
            restore_provider=restore,
            partition_policy_provider=policy,
            isolation=isolation,
            retain_volume_locks=True,
        )
        worker._run()
        self.assertIs(worker.status, CloneStatus.DONE)
        probe.assert_called_once()
        policy.assert_not_called()
        self.assertIs(restore.call_args.kwargs["isolation"], isolation)
        self.assertTrue(restore.call_args.kwargs["retain_volume_locks"])
        self.assertFalse(restore.call_args.kwargs["randomize_signature"])


if __name__ == "__main__":
    unittest.main()
